# IoT-Based Smart Gas Monitoring System (ESP32 + SQLite + FastAPI + Gemini AI)

An end-to-end industrial IoT gas monitoring platform built around an **ESP32**, **SQLite** historical storage, a **FastAPI** backend, a dark-navy **Chart.js** web dashboard, and a **Google Gemini** analysis assistant (`google-genai`).

> **Safety Notice:** Local ESP32 safety logic (Green LED on GPIO 4 for Hydrogen > 2200 raw ADC, Red LED on GPIO 5 for Temperature > 50.0 °C, and 16x2 I2C LCD alerts) runs completely independently of the laptop backend and Gemini AI. Gemini is an analytical assistant only and does not control safety hardware or certify physical safety.
>
> **Units Notice:** Methane (`GPIO 34`) and Hydrogen (`GPIO 35`) values are **raw 12-bit ADC counts (`0–4095`)**, not calibrated ppm.

---

## 1. Project Architecture

```text
+-----------------------+       Wi-Fi AP (192.168.4.0/24)       +---------------------------+
|         ESP32         |  HTTP POST every 2s -> :8000/sensor-data |      Laptop Backend       |
|  - CH4 (GPIO 34 ADC)  | --------------------------------------> |  - FastAPI (port 8000)    |
|  - H2  (GPIO 35 ADC)  |                                         |  - SQLite (gas_monitor.db)|
|  - DHT11 (GPIO 32)    |  Local Port 80 Web Server (/ & /data)   |  - Dashboard (HTML/JS/CSS)|
|  - LCD 16x2 (21, 22)  |  (preserved standalone access)          |  - Gemini AI Agent        |
|  - Green/Red LEDs     |                                         +-------------+-------------+
+-----------------------+                                                       |
                                                                 Second Adapter / Ethernet / Router
                                                                                v
                                                                      Google Gemini API
```

### Preserved Hardware Configuration
| Component | Pin / Config | Notes |
|---|---|---|
| Methane Gas Sensor (CH4) | `GPIO 34` (ADC1) | Raw 12-bit ADC (`0–4095`) |
| Hydrogen Gas Sensor (H2) | `GPIO 35` (ADC1) | Raw 12-bit ADC (`0–4095`), local threshold `2200` |
| DHT11 Temp & Humidity | `GPIO 32` | Temperature local threshold `50.0 °C` |
| Green LED | `GPIO 4` | ON when `hydrogenRaw > 2200` |
| Red LED | `GPIO 5` | ON when `temperature > 50.0 °C` |
| I2C LCD 16x2 (`0x27`) | `SDA = 21`, `SCL = 22` | Alternating 2s CH4/H2 and Temp/Humidity screens |
| ESP32 Wi-Fi AP | `ESP32_Gas_Monitor` / `12345678` | Static AP IP `192.168.4.1`, Port `80` (`/` and `/data`) |

### Directory Layout
```text
Project_code/
├── Project_code.ino                   # Original firmware (kept untouched)
├── esp32/
│   ├── backup/
│   │   └── Project_code.original.ino  # Explicit backup of original firmware
│   └── gas_monitor/
│       └── gas_monitor.ino            # Updated firmware with HTTPClient POST
├── backend/
│   ├── __init__.py
│   ├── app.py                         # FastAPI server + API routes + dashboard hosting
│   ├── database.py                    # SQLite schema, transition alerts, CSV, online backup
│   ├── gemini_agent.py                # Google Gemini (google-genai) telemetry Q&A agent
│   ├── requirements.txt               # Python dependencies
│   └── .env.example                   # Environment template (copy to backend/.env)
├── dashboard/
│   ├── index.html                     # Dark-navy industrial dashboard
│   ├── style.css
│   └── script.js                      # Chart.js + offline canvas fallback + safe DOM updates
├── data/
│   └── gas_monitor.db                 # Auto-created on startup
├── exports/                           # Optional local export directory
├── tests/
│   └── test_gas_monitor.py            # Automated pytest suite
├── .gitignore
└── README.md
```

---

## 2. Networking: ESP32 Access Point + Internet for Gemini

Because the ESP32 runs in **Wi-Fi Access Point mode** (`192.168.4.1/24`), connecting your laptop's primary Wi-Fi adapter to `ESP32_Gas_Monitor` gives you local communication with the ESP32 **without internet access**.

To use **Google Gemini AI** while staying connected to the ESP32 AP, use one of these three setups:

1. **Recommended — Second Network Adapter (Dual-Homed Laptop):**
   - Connect your **USB Wi-Fi dongle** (or built-in Wi-Fi) to `ESP32_Gas_Monitor` with static IP `192.168.4.2`, Subnet `255.255.255.0`, **leave Default Gateway blank** on this interface so Windows does not route internet traffic to the ESP32!
   - Connect your **Ethernet cable**, **USB phone tethering**, or **second Wi-Fi adapter** to your internet router. Windows will send `192.168.4.x` traffic to the ESP32 and all internet traffic (including Gemini API calls) out the internet-connected adapter.
2. **Ethernet + ESP32 Wi-Fi:**
   - Plug Ethernet into your router for internet, and connect the laptop's Wi-Fi to `ESP32_Gas_Monitor` with static IP `192.168.4.2`, subnet `255.255.255.0`, and empty gateway.
3. **Router STA Mode (Alternative for later):**
   - If you later switch the ESP32 from `WIFI_AP` to `WIFI_STA` on your home/lab router, both the ESP32 and laptop share the router's subnet and internet directly. (The current firmware preserves `WIFI_AP` as requested.)

### Configuring Static Laptop IP (`192.168.4.2`) on Windows
1. Connect your laptop Wi-Fi to **`ESP32_Gas_Monitor`** (Password: `12345678`).
2. Open **Settings > Network & internet > Wi-Fi > Hardware properties** (or `ncpa.cpl` -> right-click Wi-Fi -> **Properties** -> **Internet Protocol Version 4 (TCP/IPv4)**).
3. Select **Use the following IP address**:
   - **IP address:** `192.168.4.2`
   - **Subnet mask:** `255.255.255.0`
   - **Default gateway:** *(leave blank if using a second adapter for internet; otherwise `192.168.4.1`)*
4. Allow incoming TCP port `8000` in Windows Defender Firewall for Private networks so the ESP32 (`192.168.4.1`) can reach `http://192.168.4.2:8000/sensor-data`.

---

## 3. Software & Python Environment Setup

1. **Install Python 3.11 or 3.12** from [python.org](https://www.python.org/downloads/) (check **"Add Python to PATH"** during installation).
2. Open PowerShell in the project root (`C:\Users\aksha\OneDrive\Desktop\Project_code`):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install --upgrade pip
   pip install -r backend\requirements.txt
   ```
   *(If PowerShell blocks script activation, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.)*

---

## 4. Gemini API Key & Environment Configuration

1. Visit **Google AI Studio** (`https://aistudio.google.com/apikey`) and generate an API key.
2. Copy `backend\.env.example` to `backend\.env`:
   ```powershell
   Copy-Item backend\.env.example backend\.env
   ```
3. Edit `backend\.env` and set your real key:
   ```env
   GEMINI_API_KEY=your_actual_key_here
   GEMINI_MODEL=gemini-3.5-flash-lite
   ```
4. **Security rules:**
   - Never commit `backend/.env` to Git (`.gitignore` excludes it).
   - Never paste API keys into `dashboard/script.js` or frontend HTML.
   - `backend/app.py` never prints the key and never serves `data/` or `backend/` directories over HTTP.

---

## 5. Uploading the ESP32 Firmware

1. Open **Arduino IDE** (2.x recommended).
2. Install required libraries via **Library Manager** if not already installed:
   - `LiquidCrystal I2C` (by Frank de Brabander)
   - `DHT sensor library` (by Adafruit) + `Adafruit Unified Sensor`
   - Built-in ESP32 core libraries: `WiFi`, `WebServer`, `HTTPClient`, `Wire`
3. Open `esp32\gas_monitor\gas_monitor.ino`.
4. Select your ESP32 board (e.g., **ESP32 Dev Module**) and COM port, then click **Upload**.
5. Open Serial Monitor at `115200` baud to verify:
   - `Access Point Started`, `IP Address: 192.168.4.1`
   - `Telemetry Target: http://192.168.4.2:8000/sensor-data`
   - `[Telemetry] POST OK (201)` once the laptop is connected and backend is running.

---

## 6. Running the Backend & Opening the Dashboard

Start FastAPI from the project root:
```powershell
.\.venv\Scripts\Activate.ps1
uvicorn backend.app:app --host 0.0.0.0 --port 8000
```

- **Open Dashboard:** [http://127.0.0.1:8000](http://127.0.0.1:8000) (or `http://192.168.4.2:8000`)
- **API Docs (Swagger):** [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)
- **ESP32 Local Page (preserved):** [http://192.168.4.1](http://192.168.4.1) and [http://192.168.4.1/data](http://192.168.4.1/data)

---

## 7. Inspecting SQLite, Backups & Automated Tests

### Initialize or Back Up SQLite Database
```powershell
# Initialize empty database/tables manually (also runs automatically on server startup)
python -m backend.database --init

# Create a consistent online SQLite backup inside data/backups/
python -m backend.database --backup
```

### Inspect SQLite Records with Python
```powershell
python -c "import sqlite3; c=sqlite3.connect('data/gas_monitor.db'); print('Readings:', c.execute('SELECT COUNT(*) FROM sensor_readings').fetchone()[0]); print('Latest:', c.execute('SELECT * FROM sensor_readings ORDER BY id DESC LIMIT 5').fetchall())"
```

### Test Ingestion & API Endpoints Without Hardware
```powershell
# Send a sample reading
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/sensor-data -ContentType "application/json" -Body '{"device_id":"esp32-gas-01","methane":1250,"hydrogen":2350,"temperature":32.4,"humidity":58.0}'

# Check latest, history, alerts, status
Invoke-RestMethod http://127.0.0.1:8000/api/latest
Invoke-RestMethod "http://127.0.0.1:8000/api/history?range=1h"
Invoke-RestMethod http://127.0.0.1:8000/api/alerts
Invoke-RestMethod http://127.0.0.1:8000/api/status

# Test Gemini chat (requires GEMINI_API_KEY in backend/.env and internet)
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/chat -ContentType "application/json" -Body '{"question":"What is the current status of the gas monitoring system?"}'
```

### Run Automated Test Suite
```powershell
pytest -v
```

---

## 8. Common Errors & Solutions

| Symptom | Cause | Fix |
|---|---|---|
| `[Telemetry] POST failed (connection refused)` on ESP32 Serial | FastAPI not running or Windows Firewall blocking port `8000` | Start `uvicorn` with `--host 0.0.0.0 --port 8000` and allow TCP port `8000` in Windows Firewall |
| `[Telemetry] No station connected to ESP32 AP` | Laptop is not connected to `ESP32_Gas_Monitor` Wi-Fi | Connect laptop to `ESP32_Gas_Monitor` (`12345678`) and assign static IP `192.168.4.2` |
| `503 GEMINI_API_KEY is not configured` in chat | `backend/.env` missing or placeholder key unchanged | Create `backend/.env` from `.env.example` and set a valid `GEMINI_API_KEY` |
| `502 Gemini API request failed` | Laptop connected only to ESP32 AP with no internet route | Connect a second adapter / Ethernet to the internet and leave Default Gateway blank on the ESP32 Wi-Fi adapter |
| DHT11 shows `Error` / `null` on LCD & dashboard | Loose wiring on `GPIO 32` or missing 10k pull-up resistor | Check DHT11 VCC/GND/DATA on GPIO 32; ESP32 and backend both handle `NAN`/`null` safely without crashing |
| Charts show offline canvas mode | Laptop has no internet to load Chart.js CDN | Built-in offline HTML5 canvas fallback renders automatically; connect internet for full Chart.js tooltips |

---

## 9. Deploying to GitHub + Vercel + Supabase (Optional Cloud Mode)

The repository includes `vercel.json`, `api/index.py`, root `requirements.txt`, and PostgreSQL/Supabase support in `backend/database.py`.

### A. Push Project to GitHub
If Git is installed on your machine, run from `C:\Users\aksha\OneDrive\Desktop\Project_code`:
```powershell
git init
git branch -M main
git add .
git commit -m "Initial commit: ESP32 Gas Monitoring System with FastAPI, SQLite/Postgres, Dashboard & Gemini AI"
git remote add origin https://github.com/yoyoyo148323269-ctrl/akashay.git
git push -u origin main
```
*(Verify `git status` does not list `backend/.env` or `data/*.db`—both are excluded by `.gitignore`.)*

### B. Configure Vercel Environment Variables
In your Vercel Project **Settings → Environment Variables**, add:
- `GEMINI_API_KEY` = your Google Gemini API key
- `GEMINI_MODEL` = `gemini-3.5-flash-lite`
- `DATABASE_URL` = your Supabase PostgreSQL URI (e.g. `postgresql://postgres:YOUR_PASSWORD@db.YOUR_PROJECT.supabase.co:5432/postgres?sslmode=require` or Supabase Session/Transaction Pooler URI)
- `DEVICE_API_KEY` = a strong random secret string (optional, protects `POST /sensor-data` on the public internet)

> **Important:** Without `DATABASE_URL` on Vercel, SQLite falls back to `/tmp/gas_monitor.db`, which is **ephemeral** and resets between serverless cold starts. Setting `DATABASE_URL` to Supabase PostgreSQL gives persistent storage.

### C. Flash Cloud-Capable ESP32 Firmware (if sending directly to Vercel)
1. Open `esp32/gas_monitor_cloud/gas_monitor_cloud.ino` in Arduino IDE.
2. Set `sta_ssid`, `sta_password` (your Wi-Fi router with internet), `cloudBackendUrl` (`https://<your-vercel-domain>/sensor-data`), and `deviceApiKey` (matching `DEVICE_API_KEY`).
3. Upload to ESP32. It runs in `WIFI_AP_STA` mode so both your local `ESP32_Gas_Monitor` AP (`192.168.4.1`) and cloud telemetry work together.

