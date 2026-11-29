"""Google Gemini AI monitoring & research agent grounded in SQLite sensor telemetry."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:
    from google import genai
    from google.genai import types
except ImportError:  # pragma: no cover - handled gracefully if SDK missing
    genai = None  # type: ignore[assignment]
    types = None  # type: ignore[assignment]

from backend.database import GasMonitorDatabase, parse_utc_iso, to_utc_iso, utc_now

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# Load both backend/.env and root .env if present (without overriding real OS env vars)
load_dotenv(dotenv_path=PROJECT_ROOT / "backend" / ".env", override=False)
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GEMINI_MODELS = (
    "gemini-3.5-flash",
    "gemini-3.7-flash",
    "gemini-3.8-flash",
)
GEMINI_TIMEOUT_MS = 20000

SYSTEM_INSTRUCTION = """You are a Senior Industrial IoT Gas Monitoring Engineer & Research Analyst.
You monitor and analyze telemetry stored in the local SQLite database for an ESP32 gas monitoring node.

STRICT GROUNDING & SAFETY RULES:
1. Base every claim, number, timestamp, correlation, and trend strictly on the SQLite telemetry context and tool outputs.
2. NEVER invent, estimate, or extrapolate missing sensor values or timestamps.
3. If data for a requested time window or sensor is empty, null, or insufficient, state that clearly.
4. UNITS & CALIBRATION:
   - Methane (CH4, GPIO 34) and Hydrogen (H2, GPIO 35) are RAW 12-bit ADC counts (range 0-4095), NOT calibrated ppm.
   - Always label Methane and Hydrogen values as "raw ADC" and explain when relevant that calibrated ppm requires sensor-specific calibration curves and baseline R0/RL characterization.
   - Temperature is in degrees Celsius (°C) and Humidity is in percent (%). Null values indicate a DHT11 NAN/read error.
5. SAFETY BOUNDARY:
   - You are an informational monitoring, diagnostic, and research assistant ONLY.
   - You do NOT control safety hardware (LEDs, relays, alarms) and you CANNOT declare a physical area "safe" to enter.
   - Local ESP32 hardware alarms (Green LED for H2 > 2200 raw ADC, Red LED for Temp > 50.0 °C) operate independently of this AI.
6. Use the available database inspection tools whenever the user asks about specific windows, correlations, anomalies, or comparisons not fully answered in the initial snapshot.
7. Timestamps in the database are stored in UTC ISO-8601 format; cite timestamps clearly with "UTC".
"""


class GeminiConfigError(RuntimeError):
    """Raised when Gemini API credentials or SDK are unavailable."""


class GeminiServiceError(RuntimeError):
    """Raised when the Gemini API call fails (offline, quota, upstream error)."""


def _get_api_key() -> str:
    return os.getenv("GEMINI_API_KEY", "").strip()


def _get_model_name() -> str:
    return os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL


def is_gemini_configured() -> dict[str, Any]:
    """Return non-sensitive Gemini configuration status."""
    api_key = _get_api_key()
    return {
        "sdk_installed": genai is not None,
        "api_key_configured": bool(api_key) and api_key != "your_gemini_api_key_here",
        "model": _get_model_name(),
    }


def _downsample_readings(rows: list[dict[str, Any]], max_points: int = 48) -> list[dict[str, Any]]:
    """Select evenly spaced samples from chronological readings to keep prompt concise."""
    if len(rows) <= max_points:
        return rows
    step = (len(rows) - 1) / (max_points - 1)
    indices = sorted({round(i * step) for i in range(max_points)})
    return [rows[i] for i in indices]


def _pearson_correlation(xs: list[float], ys: list[float]) -> float | None:
    """Compute Pearson correlation coefficient r in [-1, 1] when variance is non-zero."""
    n = len(xs)
    if n < 3 or n != len(ys):
        return None
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    den_x = sum((x - mean_x) ** 2 for x in xs)
    den_y = sum((y - mean_y) ** 2 for y in ys)
    denom = math.sqrt(den_x * den_y)
    if denom == 0.0:
        return None
    return round(num / denom, 3)


def _detect_spikes(
    rows: list[dict[str, Any]],
    metric: str,
    z_threshold: float = 2.5,
    max_events: int = 8,
) -> dict[str, Any]:
    """Detect statistical spikes (mean + z * std) and recent slope for a metric."""
    pts = [(r["timestamp"], float(r[metric])) for r in rows if r.get(metric) is not None]
    if len(pts) < 5:
        return {"sample_count": len(pts), "spike_count": 0, "spikes": [], "recent_rate_per_min": None}

    vals = [v for _, v in pts]
    mean_v = sum(vals) / len(vals)
    variance = sum((v - mean_v) ** 2 for v in vals) / len(vals)
    std_v = math.sqrt(variance)

    spikes: list[dict[str, Any]] = []
    if std_v > 1e-6:
        for ts, v in pts:
            z = (v - mean_v) / std_v
            if z >= z_threshold:
                spikes.append({"timestamp": ts, "value": round(v, 2), "z_score": round(z, 2)})

    # Recent rate of change over up to the last 10 samples
    recent = pts[-10:]
    rate_per_min: float | None = None
    if len(recent) >= 2:
        dt_sec = (parse_utc_iso(recent[-1][0]) - parse_utc_iso(recent[0][0])).total_seconds()
        if dt_sec > 0.5:
            rate_per_min = round(((recent[-1][1] - recent[0][1]) / dt_sec) * 60.0, 2)

    return {
        "sample_count": len(pts),
        "mean": round(mean_v, 2),
        "std_dev": round(std_v, 2),
        "spike_count": len(spikes),
        "spikes": spikes[-max_events:],
        "recent_rate_per_min": rate_per_min,
    }


def compute_research_diagnostics(
    db: GasMonitorDatabase,
    *,
    hours: float = 24.0,
    device_id: str | None = None,
) -> dict[str, Any]:
    """Compute deterministic monitoring, correlation, spike, and sensor-health diagnostics."""
    rows = db.get_history(hours=hours, limit=5000, device_id=device_id)
    latest = db.get_latest_reading(device_id=device_id)
    total = len(rows)

    dht_null_temp = sum(1 for r in rows if r.get("temperature") is None)
    dht_null_hum = sum(1 for r in rows if r.get("humidity") is None)

    avg_interval_sec: float | None = None
    if total >= 2:
        span_sec = (
            parse_utc_iso(rows[-1]["timestamp"]) - parse_utc_iso(rows[0]["timestamp"])
        ).total_seconds()
        if span_sec > 0:
            avg_interval_sec = round(span_sec / (total - 1), 2)

    ch4_vals = [float(r["methane"]) for r in rows]
    h2_vals = [float(r["hydrogen"]) for r in rows]
    ch4_h2_corr = _pearson_correlation(ch4_vals, h2_vals)

    th_pairs = [
        (float(r["temperature"]), float(r["humidity"]))
        for r in rows
        if r.get("temperature") is not None and r.get("humidity") is not None
    ]
    temp_hum_corr = _pearson_correlation(
        [p[0] for p in th_pairs],
        [p[1] for p in th_pairs],
    )

    headroom: dict[str, Any] = {}
    if latest:
        headroom = {
            "methane_pct_of_warning": round((latest["methane"] / db.thresholds.methane_warning) * 100.0, 1),
            "hydrogen_pct_of_warning": round((latest["hydrogen"] / db.thresholds.hydrogen_warning) * 100.0, 1),
            "temperature_pct_of_warning": (
                round((latest["temperature"] / db.thresholds.temperature_warning) * 100.0, 1)
                if latest.get("temperature") is not None
                else None
            ),
        }

    return {
        "window_hours": hours,
        "sample_count": total,
        "avg_sampling_interval_sec": avg_interval_sec,
        "dht11_health": {
            "temperature_null_count": dht_null_temp,
            "humidity_null_count": dht_null_hum,
            "dropout_rate_pct": round((dht_null_temp / total) * 100.0, 1) if total else None,
        },
        "threshold_headroom": headroom,
        "correlations": {
            "methane_vs_hydrogen_r": ch4_h2_corr,
            "temperature_vs_humidity_r": temp_hum_corr,
        },
        "anomalies_and_rates": {
            "methane": _detect_spikes(rows, "methane"),
            "hydrogen": _detect_spikes(rows, "hydrogen"),
            "temperature": _detect_spikes(rows, "temperature"),
        },
    }


def build_telemetry_context(
    db: GasMonitorDatabase,
    *,
    offline_timeout_seconds: int = 10,
) -> dict[str, Any]:
    """Collect a grounded snapshot of live, historical, diagnostic, and alert data from SQLite."""
    now_dt = utc_now()
    today_start = datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=timezone.utc)
    yesterday_start = today_start - timedelta(days=1)

    devices = db.evaluate_offline_devices(
        offline_timeout_seconds=offline_timeout_seconds,
        now=now_dt,
    )
    latest = db.get_latest_reading()
    active_alerts = db.get_active_alert_states()
    recent_alerts = db.get_alerts(limit=25)
    today_summary = db.get_period_summary(
        start_iso=to_utc_iso(today_start),
        end_iso=to_utc_iso(now_dt),
    )
    yesterday_summary = db.get_period_summary(
        start_iso=to_utc_iso(yesterday_start),
        end_iso=to_utc_iso(today_start),
    )
    trend_24h = db.get_trend_analysis(hours=24.0)
    trend_1h = db.get_trend_analysis(hours=1.0)
    history_24h = db.get_history(hours=24.0, limit=1000)
    diagnostics_24h = compute_research_diagnostics(db, hours=24.0)

    return {
        "generated_at_utc": to_utc_iso(now_dt),
        "units_note": {
            "methane": "raw 12-bit ADC (0-4095), not calibrated ppm",
            "hydrogen": "raw 12-bit ADC (0-4095), not calibrated ppm",
            "temperature": "degrees Celsius (null means DHT11 NAN)",
            "humidity": "relative humidity percent (null means DHT11 NAN)",
        },
        "thresholds": db.thresholds.to_dict(),
        "offline_timeout_seconds": offline_timeout_seconds,
        "device_status": devices,
        "latest_reading": latest,
        "active_threshold_breaches": active_alerts,
        "recent_alerts": recent_alerts,
        "today_utc_summary": today_summary,
        "yesterday_utc_summary": yesterday_summary,
        "trend_last_1h": trend_1h,
        "trend_last_24h": trend_24h,
        "diagnostics_24h": diagnostics_24h,
        "sampled_readings_last_24h": _downsample_readings(history_24h, max_points=24),
    }


class GasMonitorGeminiAgent:
    """Official google-genai client with SQLite tool calling and research analysis."""

    def __init__(
        self,
        db: GasMonitorDatabase,
        *,
        offline_timeout_seconds: int = 10,
    ) -> None:
        self.db = db
        self.offline_timeout_seconds = offline_timeout_seconds

    def _build_tools(self) -> list[Any]:
        """Create read-only SQLite query tools for Gemini automatic function calling."""
        db = self.db
        timeout_sec = self.offline_timeout_seconds

        def get_latest_telemetry(device_id: str = "") -> dict[str, Any]:
            """Get latest sensor reading, device connection state, and active alerts."""
            target = device_id.strip() or None
            return {
                "devices": db.evaluate_offline_devices(offline_timeout_seconds=timeout_sec),
                "latest_reading": db.get_latest_reading(device_id=target),
                "active_alerts": db.get_active_alert_states(device_id=target),
            }

        def query_sensor_history(hours: float = 24.0, limit: int = 100) -> dict[str, Any]:
            """Retrieve downsampled historical readings and summary statistics for the last N hours."""
            safe_hours = max(0.05, min(float(hours), 720.0))
            safe_limit = max(1, min(int(limit), 200))
            rows = db.get_history(hours=safe_hours, limit=2000)
            start_iso = to_utc_iso(utc_now() - timedelta(hours=safe_hours))
            return {
                "hours": safe_hours,
                "total_points_found": len(rows),
                "summary": db.get_period_summary(start_iso=start_iso),
                "sampled_readings": _downsample_readings(rows, max_points=safe_limit),
            }

        def get_alerts_history(limit: int = 25, active_only: bool = False) -> dict[str, Any]:
            """Fetch recent threshold, recovery, and offline/online alerts from SQLite."""
            safe_limit = max(1, min(int(limit), 200))
            return {
                "active_threshold_breaches": db.get_active_alert_states(),
                "alerts": db.get_alerts(limit=safe_limit, active_only=active_only),
            }

        def analyze_sensor_diagnostics(hours: float = 24.0) -> dict[str, Any]:
            """Run statistical diagnostics: CH4/H2 correlation, z-score spikes, rate of change, and DHT11 health."""
            safe_hours = max(0.05, min(float(hours), 720.0))
            return compute_research_diagnostics(db, hours=safe_hours)

        def compare_time_periods(recent_hours: float = 24.0, previous_hours: float = 24.0) -> dict[str, Any]:
            """Compare two consecutive time windows (e.g., last 24h vs previous 24h)."""
            r_h = max(0.1, min(float(recent_hours), 360.0))
            p_h = max(0.1, min(float(previous_hours), 360.0))
            now_dt = utc_now()
            split_dt = now_dt - timedelta(hours=r_h)
            prev_start = split_dt - timedelta(hours=p_h)
            return {
                "recent_window_hours": r_h,
                "previous_window_hours": p_h,
                "recent_summary": db.get_period_summary(
                    start_iso=to_utc_iso(split_dt),
                    end_iso=to_utc_iso(now_dt),
                ),
                "previous_summary": db.get_period_summary(
                    start_iso=to_utc_iso(prev_start),
                    end_iso=to_utc_iso(split_dt),
                ),
            }

        return [
            get_latest_telemetry,
            query_sensor_history,
            get_alerts_history,
            analyze_sensor_diagnostics,
            compare_time_periods,
        ]

    def _invoke_gemini(self, prompt: str, *, max_output_tokens: int = 4096) -> tuple[str, str, dict[str, Any]]:
        if genai is None or types is None:
            raise GeminiConfigError(
                "google-genai SDK is not installed. Run: pip install google-genai python-dotenv"
            )

        api_key = _get_api_key()
        if not api_key or api_key == "your_gemini_api_key_here":
            raise GeminiConfigError(
                "GEMINI_API_KEY is not configured. Add a valid key to backend/.env."
            )

        model_name = _get_model_name()
        context = build_telemetry_context(
            self.db,
            offline_timeout_seconds=self.offline_timeout_seconds,
        )

        # Compact JSON keeps prompt concise and minimizes model latency
        full_prompt = (
            "SQLITE TELEMETRY & DIAGNOSTICS SNAPSHOT (JSON):\n"
            f"{json.dumps(context, separators=(',', ':'))}\n\n"
            f"{prompt}"
        )

        try:
            retry_cls = getattr(types, "HttpRetryOptions", None)
            http_opts = (
                types.HttpOptions(timeout=GEMINI_TIMEOUT_MS, retry_options=retry_cls(attempts=1))
                if retry_cls is not None
                else types.HttpOptions(timeout=GEMINI_TIMEOUT_MS)
            )
            client = genai.Client(api_key=api_key, http_options=http_opts)
            config = types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                tools=self._build_tools(),
                temperature=0.2,
                max_output_tokens=max_output_tokens,
            )

            candidate_models: list[str] = []
            for m in (model_name, *FALLBACK_GEMINI_MODELS):
                if m and m not in candidate_models:
                    candidate_models.append(m)

            last_exc: Exception | None = None
            answer_text = ""
            used_model = model_name

            for candidate in candidate_models:
                try:
                    response = client.models.generate_content(
                        model=candidate,
                        contents=full_prompt,
                        config=config,
                    )
                    answer_text = (response.text or "").strip()
                    if answer_text:
                        used_model = candidate
                        break
                except Exception as exc:
                    err_str = str(exc)
                    last_exc = exc
                    if any(
                        code in err_str
                        for code in ("503", "504", "404", "UNAVAILABLE", "DEADLINE_EXCEEDED", "NOT_FOUND", "timed out")
                    ):
                        continue
                    raise

            if not answer_text:
                if last_exc is not None:
                    raise last_exc
                raise GeminiServiceError("Gemini returned an empty response.")
        except GeminiConfigError:
            raise
        except GeminiServiceError:
            raise
        except Exception as exc:
            safe_msg = str(exc).replace(api_key, "[REDACTED]")
            raise GeminiServiceError(
                f"Gemini API request failed ({safe_msg}). "
                "Verify internet access on the laptop and check your GEMINI_API_KEY / GEMINI_MODEL."
            ) from exc

        return answer_text, used_model, context

    def answer_question(self, question: str) -> dict[str, Any]:
        """Answer a user question using SQLite tools, diagnostics, and Gemini."""
        cleaned = question.strip()
        if not cleaned:
            raise ValueError("Question cannot be empty.")

        answer_text, model_name, context = self._invoke_gemini(
            f"USER QUESTION:\n{cleaned}",
            max_output_tokens=4096,
        )
        return {
            "question": cleaned,
            "answer": answer_text,
            "model": model_name,
            "generated_at_utc": context["generated_at_utc"],
            "data_points_24h": context["trend_last_24h"]["overall"]["count"],
        }

    def generate_research_report(self, hours: float = 24.0) -> dict[str, Any]:
        """Generate a structured monitoring & research brief from SQLite diagnostics."""
        safe_hours = max(0.25, min(float(hours), 720.0))
        diagnostics = compute_research_diagnostics(self.db, hours=safe_hours)
        prompt = (
            f"TASK: Generate a concise Engineering & Research Monitoring Report covering the last {safe_hours:g} hours.\n"
            "Include:\n"
            "1. System & Sensor Health Summary (ESP32 uptime/cadence, DHT11 NAN/dropout rate).\n"
            "2. Gas & Thermal Behavior (CH4/H2 raw ADC headroom, trends, rate of change, and spikes).\n"
            "3. Cross-Sensor Correlation Findings (interpret CH4-H2 correlation r and Temp-Humidity r strictly from data).\n"
            "4. Alert Events Summary & Suggested Sensor Calibration/Diagnostic Next Steps.\n"
            "If data is sparse or empty, explicitly state what is missing without inventing numbers."
        )
        report_text, model_name, context = self._invoke_gemini(
            prompt,
            max_output_tokens=4096,
        )
        return {
            "hours": safe_hours,
            "report": report_text,
            "diagnostics": diagnostics,
            "model": model_name,
            "generated_at_utc": context["generated_at_utc"],
        }
