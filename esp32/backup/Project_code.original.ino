
#include <WiFi.h>
#include <WebServer.h>
#include <Wire.h>
#include <LiquidCrystal_I2C.h>
#include <DHT.h>

// ---------- LED PINS ----------
#define GREEN_LED_PIN 4
#define RED_LED_PIN   5

// ---------- THRESHOLDS ----------
#define HYDROGEN_THRESHOLD 2200
#define TEMP_THRESHOLD 50.0

// ---------- SENSOR PINS ----------
#define METHANE_PIN 34
#define HYDROGEN_PIN 35
#define DHT_PIN 32
#define DHT_TYPE DHT11

// ---------- LCD PINS ----------
#define SDA_PIN 21
#define SCL_PIN 22

LiquidCrystal_I2C lcd(0x27, 16, 2);

// ---------- WIFI ACCESS POINT ----------
const char* ap_ssid = "ESP32_Gas_Monitor";
const char* ap_password = "12345678";

// ---------- OBJECTS ----------
WebServer server(80);
DHT dht(DHT_PIN, DHT_TYPE);

// ---------- SENSOR VALUES ----------
int methaneRaw = 0;
int hydrogenRaw = 0;

float temperature = NAN;
float humidity = NAN;

// ---------- TIMERS ----------
unsigned long lastRead = 0;
unsigned long lastLCD = 0;

const unsigned long readInterval = 2000;
const unsigned long lcdInterval = 2000;

bool lcdPage = false;


// ---------- READ SENSORS ----------
void readSensors() {

  methaneRaw = analogRead(METHANE_PIN);
  hydrogenRaw = analogRead(HYDROGEN_PIN);

  float t = dht.readTemperature();
  float h = dht.readHumidity();

  if (!isnan(t)) {
    temperature = t;
  }

  if (!isnan(h)) {
    humidity = h;
  }

  // Green LED: Hydrogen threshold
  digitalWrite(
    GREEN_LED_PIN,
    hydrogenRaw > HYDROGEN_THRESHOLD ? HIGH : LOW
  );

  // Red LED: Temperature threshold
  digitalWrite(
    RED_LED_PIN,
    (!isnan(temperature) &&
     temperature > TEMP_THRESHOLD) ? HIGH : LOW
  );
}


// ---------- LCD DISPLAY ----------
void updateLCD() {

  lcd.clear();

  if (!lcdPage) {

    // SCREEN 1: GAS READINGS

    lcd.setCursor(0, 0);
    lcd.print("CH4: ");
    lcd.print(methaneRaw);

    lcd.setCursor(0, 1);
    lcd.print("H2 : ");
    lcd.print(hydrogenRaw);

  }
  else {

    // SCREEN 2: TEMPERATURE AND HUMIDITY

    lcd.setCursor(0, 0);
    lcd.print("Temp: ");

    if (isnan(temperature)) {
      lcd.print("Error");
    }
    else {
      lcd.print(temperature, 1);
      lcd.write((uint8_t)223);
      lcd.print("C");
    }

    lcd.setCursor(0, 1);
    lcd.print("Humidity: ");

    if (isnan(humidity)) {
      lcd.print("Error");
    }
    else {
      lcd.print(humidity, 1);
      lcd.print("%");
    }

  }

  lcdPage = !lcdPage;
}


// ---------- WEBPAGE ----------
void handleRoot() {

  String html = R"rawliteral(

<!DOCTYPE html>
<html>

<head>

<meta name="viewport"
content="width=device-width, initial-scale=1">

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
  grid-template-columns:
  repeat(auto-fit,minmax(210px,1fr));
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

.name {
  color:#cbd5e1;
}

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
<p>Live Sensor Dashboard</p>

</header>

<div class="grid">

<div class="card">
<div class="name">Methane (CH4)</div>
<div class="value" id="ch4">--</div>
<div class="unit">Raw ADC / GPIO 34</div>
</div>

<div class="card">
<div class="name">Hydrogen (H2)</div>
<div class="value" id="h2">--</div>
<div class="unit">Raw ADC / GPIO 35</div>
</div>

<div class="card">
<div class="name">Temperature</div>
<div class="value">
<span id="temp">--</span> °C
</div>
<div class="unit">DHT11 / GPIO 32</div>
</div>

<div class="card">
<div class="name">Humidity</div>
<div class="value">
<span id="hum">--</span> %
</div>
<div class="unit">DHT11 / GPIO 32</div>
</div>

</div>

<footer>
Auto refresh: 2 seconds
</footer>

<script>

async function updateData() {

  try {

    const response = await fetch('/data');
    const d = await response.json();

    document.getElementById('ch4').textContent =
      d.methane;

    document.getElementById('h2').textContent =
      d.hydrogen;

    document.getElementById('temp').textContent =
      d.temperature === null ? '--' :
      d.temperature.toFixed(1);

    document.getElementById('hum').textContent =
      d.humidity === null ? '--' :
      d.humidity.toFixed(1);

  }

  catch(e) {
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


// ---------- JSON SENSOR DATA ----------
void handleData() {

  String json = "{";

  json += "\"methane\":";
  json += String(methaneRaw);

  json += ",\"hydrogen\":";
  json += String(hydrogenRaw);

  json += ",\"temperature\":";

  json += isnan(temperature) ?
          "null" : String(temperature, 1);

  json += ",\"humidity\":";

  json += isnan(humidity) ?
          "null" : String(humidity, 1);

  json += "}";

  server.send(200, "application/json", json);
}


// ---------- SETUP ----------
void setup() {

  Serial.begin(115200);

  // LED SETUP
  pinMode(GREEN_LED_PIN, OUTPUT);
  pinMode(RED_LED_PIN, OUTPUT);

  digitalWrite(GREEN_LED_PIN, LOW);
  digitalWrite(RED_LED_PIN, LOW);

  // ADC SETUP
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

  // WIFI ACCESS POINT
  WiFi.mode(WIFI_AP);

  bool apStarted =
  WiFi.softAP(ap_ssid, ap_password);

  if (apStarted) {

    Serial.println("Access Point Started");

    Serial.print("SSID: ");
    Serial.println(ap_ssid);

    Serial.print("Password: ");
    Serial.println(ap_password);

    Serial.print("IP Address: ");
    Serial.println(WiFi.softAPIP());

  }

  else {

    Serial.println("Access Point Failed");

  }

  // WEB SERVER
  server.on("/", HTTP_GET, handleRoot);

  server.on("/data", HTTP_GET, handleData);

  server.begin();

  Serial.println("Web Server Started");

  // INITIAL SENSOR READING
  readSensors();

  updateLCD();

}


// ---------- MAIN LOOP ----------
void loop() {

  server.handleClient();

  unsigned long now = millis();

  // SENSOR READING EVERY 2 SECONDS
  if (now - lastRead >= readInterval) {

    lastRead = now;

    readSensors();

    Serial.printf(
      "CH4: %d | H2: %d | Temp: %.1f | Humidity: %.1f\n",
      methaneRaw,
      hydrogenRaw,
      temperature,
      humidity
    );

  }

  // LCD UPDATE EVERY 2 SECONDS
  if (now - lastLCD >= lcdInterval) {

    lastLCD = now;

    updateLCD();

  }

}
