/*
 * ESP32 Smart Gas Monitoring System - Cloud + Local AP Firmware (WIFI_AP_STA)
 * -------------------------------------------------------------------------
 * Use this sketch when deploying the FastAPI backend on Vercel + Supabase.
 * For local laptop-only AP mode (192.168.4.2:8000), use:
 *   esp32/gas_monitor/gas_monitor.ino
 *
 * Preserves all original hardware pins, local safety LEDs, 16x2 I2C LCD
 * alternating screens, DHT11 handling, SoftAP (ESP32_Gas_Monitor), and
 * local port 80 web server (/ and /data), while adding Station (STA) Wi-Fi
 * and HTTPS POST to your Vercel backend.
 */

#include <WiFi.h>
#include <WiFiClientSecure.h>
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

// ---------- ROUTER WI-FI FOR INTERNET / VERCEL (CONFIGURE BEFORE UPLOAD) ----------
const char* sta_ssid     = "YOUR_ROUTER_WIFI_SSID";
const char* sta_password = "YOUR_ROUTER_WIFI_PASSWORD";

// ---------- VERCEL CLOUD ENDPOINT (CONFIGURE BEFORE UPLOAD) ----------
const char* cloudBackendUrl = "https://YOUR-PROJECT.vercel.app/sensor-data";
const char* deviceApiKey    = "YOUR_DEVICE_API_KEY"; // Must match Vercel DEVICE_API_KEY (or leave "" if unset)
const char* deviceId        = "esp32-gas-01";

const uint16_t HTTP_CONNECT_TIMEOUT_MS  = 1500;
const uint16_t HTTP_READ_TIMEOUT_MS     = 2000;
const uint8_t  MAX_DHT_FAILS_BEFORE_NAN = 3;

// ---------- OBJECTS ----------
WebServer server(80);
DHT dht(DHT_PIN, DHT_TYPE);

// ---------- SENSOR VALUES (RAW 12-BIT ADC 0-4095) ----------
int methaneRaw  = 0;
int hydrogenRaw = 0;

float temperature = NAN;
float humidity    = NAN;

uint8_t tempFailCount = 0;
uint8_t humFailCount  = 0;

unsigned long lastRead = 0;
unsigned long lastLCD  = 0;
const unsigned long readInterval = 2000;
const unsigned long lcdInterval  = 2000;
bool lcdPage = false;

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
  json += (isnan(temperature) || !isfinite(temperature)) ? "null" : String(temperature, 1);
  json += ",\"humidity\":";
  json += (isnan(humidity) || !isfinite(humidity)) ? "null" : String(humidity, 1);
  json += "}";
  return json;
}

void readSensors() {
  methaneRaw  = analogRead(METHANE_PIN);
  hydrogenRaw = analogRead(HYDROGEN_PIN);

  float t = dht.readTemperature();
  float h = dht.readHumidity();

  if (!isnan(t) && isfinite(t)) {
    temperature   = t;
    tempFailCount = 0;
  } else {
    if (tempFailCount < MAX_DHT_FAILS_BEFORE_NAN) tempFailCount++;
    if (tempFailCount >= MAX_DHT_FAILS_BEFORE_NAN) temperature = NAN;
  }

  if (!isnan(h) && isfinite(h)) {
    humidity     = h;
    humFailCount = 0;
  } else {
    if (humFailCount < MAX_DHT_FAILS_BEFORE_NAN) humFailCount++;
    if (humFailCount >= MAX_DHT_FAILS_BEFORE_NAN) humidity = NAN;
  }

  // Local hardware alarms operate independently of Wi-Fi / cloud
  digitalWrite(GREEN_LED_PIN, hydrogenRaw > HYDROGEN_THRESHOLD ? HIGH : LOW);
  digitalWrite(RED_LED_PIN, (!isnan(temperature) && temperature > TEMP_THRESHOLD) ? HIGH : LOW);
}

void updateLCD() {
  lcd.clear();
  if (!lcdPage) {
    lcd.setCursor(0, 0);
    lcd.print("CH4: ");
    lcd.print(methaneRaw);
    lcd.setCursor(0, 1);
    lcd.print("H2 : ");
    lcd.print(hydrogenRaw);
  } else {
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

void sendTelemetryToCloud() {
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("[Cloud] Router STA not connected; skipping HTTPS POST.");
    return;
  }

  server.handleClient();

  WiFiClientSecure client;
  // For production hardening, replace setInsecure() with Vercel's Root CA certificate
  client.setInsecure();

  HTTPClient http;
  http.setConnectTimeout(HTTP_CONNECT_TIMEOUT_MS);
  http.setTimeout(HTTP_READ_TIMEOUT_MS);

  if (!http.begin(client, cloudBackendUrl)) {
    Serial.println("[Cloud] HTTP begin() failed.");
    return;
  }

  http.addHeader("Content-Type", "application/json");
  if (strlen(deviceApiKey) > 0) {
    http.addHeader("X-Device-Key", deviceApiKey);
  }

  int httpCode = http.POST(buildSensorJson(true));
  if (httpCode > 0) {
    Serial.printf("[Cloud] POST status: %d\n", httpCode);
  } else {
    Serial.printf("[Cloud] POST failed: %s\n", http.errorToString(httpCode).c_str());
  }
  http.end();

  server.handleClient();
}

void handleRoot() {
  String html = R"rawliteral(
<!DOCTYPE html>
<html>
<head>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ESP32 Gas Monitoring</title>
<style>
body{margin:0;font-family:Arial,sans-serif;background:#101827;color:#f8fafc;text-align:center;}
header{padding:24px 10px;background:#172554;}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:15px;max-width:850px;margin:25px auto;padding:0 15px;}
.card{background:#1e293b;padding:22px 12px;border-radius:14px;border:1px solid #334155;}
.value{font-size:30px;color:#38bdf8;margin:14px 0;font-weight:bold;}
.unit{font-size:13px;color:#94a3b8;}
</style>
</head>
<body>
<header><h2>ESP32 Gas Monitoring</h2><p>Local AP + Cloud Telemetry</p></header>
<div class="grid">
<div class="card"><div>Methane (CH4)</div><div class="value" id="ch4">--</div><div class="unit">Raw ADC / GPIO 34</div></div>
<div class="card"><div>Hydrogen (H2)</div><div class="value" id="h2">--</div><div class="unit">Raw ADC / GPIO 35</div></div>
<div class="card"><div>Temperature</div><div class="value"><span id="temp">--</span> &deg;C</div><div class="unit">DHT11 / GPIO 32</div></div>
<div class="card"><div>Humidity</div><div class="value"><span id="hum">--</span> %</div><div class="unit">DHT11 / GPIO 32</div></div>
</div>
<script>
async function updateData(){try{const r=await fetch('/data');const d=await r.json();document.getElementById('ch4').textContent=d.methane;document.getElementById('h2').textContent=d.hydrogen;document.getElementById('temp').textContent=d.temperature===null?'--':d.temperature.toFixed(1);document.getElementById('hum').textContent=d.humidity===null?'--':d.humidity.toFixed(1);}catch(e){}}
updateData();setInterval(updateData,2000);
</script>
</body>
</html>
)rawliteral";
  server.send(200, "text/html", html);
}

void handleData() {
  server.send(200, "application/json", buildSensorJson(false));
}

void setup() {
  Serial.begin(115200);

  pinMode(GREEN_LED_PIN, OUTPUT);
  pinMode(RED_LED_PIN, OUTPUT);
  digitalWrite(GREEN_LED_PIN, LOW);
  digitalWrite(RED_LED_PIN, LOW);

  analogReadResolution(12);
  Wire.begin(SDA_PIN, SCL_PIN);
  lcd.init();
  lcd.backlight();
  lcd.setCursor(0, 0);
  lcd.print("Gas Monitoring");
  lcd.setCursor(0, 1);
  lcd.print("Cloud + AP...");

  dht.begin();
  delay(2000);

  // Dual AP + STA mode: keeps ESP32_Gas_Monitor AP active while connecting to router
  WiFi.mode(WIFI_AP_STA);
  WiFi.softAP(ap_ssid, ap_password);
  WiFi.begin(sta_ssid, sta_password);

  Serial.print("AP IP: ");
  Serial.println(WiFi.softAPIP());
  Serial.print("Connecting STA to router");
  unsigned long waitStart = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - waitStart < 8000) {
    delay(250);
    Serial.print(".");
  }
  Serial.println();
  if (WiFi.status() == WL_CONNECTED) {
    Serial.print("STA IP: ");
    Serial.println(WiFi.localIP());
  } else {
    Serial.println("STA connect timed out; local AP and alarms remain active.");
  }

  server.on("/", HTTP_GET, handleRoot);
  server.on("/data", HTTP_GET, handleData);
  server.begin();

  readSensors();
  updateLCD();
}

void loop() {
  server.handleClient();
  unsigned long now = millis();

  if (now - lastRead >= readInterval) {
    lastRead = now;
    readSensors();
    sendTelemetryToCloud();
  }

  if (now - lastLCD >= lcdInterval) {
    lastLCD = now;
    updateLCD();
  }
}
