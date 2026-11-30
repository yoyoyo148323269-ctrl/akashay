"""FastAPI backend for the IoT Smart Gas Monitoring System."""

from __future__ import annotations

import hmac
import math
import os
import queue
import re
import sys
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, Request, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from backend.database import (
    GasMonitorDatabase,
    ThresholdConfig,
    to_utc_iso,
    utc_now,
)
from backend.gemini_agent import (
    GasMonitorGeminiAgent,
    GeminiConfigError,
    GeminiServiceError,
    compute_research_diagnostics,
    is_gemini_configured,
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PROJECT_ROOT / "dashboard"

load_dotenv(dotenv_path=PROJECT_ROOT / "backend" / ".env", override=False)
load_dotenv(dotenv_path=PROJECT_ROOT / ".env", override=False)

DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

RANGE_TO_HOURS: dict[str, float | None] = {
    "15m": 0.25,
    "1h": 1.0,
    "6h": 6.0,
    "24h": 24.0,
    "7d": 168.0,
    "all": None,
}


class SensorDataPayload(BaseModel):
    """Validated JSON payload sent by the ESP32 every 2 seconds."""

    methane: int = Field(..., ge=0, le=4095, description="Raw 12-bit ADC value (0-4095)")
    hydrogen: int = Field(..., ge=0, le=4095, description="Raw 12-bit ADC value (0-4095)")
    temperature: float | None = Field(
        default=None,
        ge=-40.0,
        le=125.0,
        description="Temperature in Celsius (null if DHT11 NAN)",
    )
    humidity: float | None = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Relative humidity percent (null if DHT11 NAN)",
    )
    device_id: str = Field(default="esp32-gas-01", min_length=1, max_length=64)
    reading_type: str | None = Field(default="raw_adc", max_length=32)

    @field_validator("temperature", "humidity")
    @classmethod
    def check_finite(cls, value: float | None) -> float | None:
        if value is not None and not math.isfinite(value):
            raise ValueError("Sensor value must be finite or null.")
        return value

    @field_validator("device_id")
    @classmethod
    def check_device_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not DEVICE_ID_RE.match(cleaned):
            raise ValueError(
                "device_id must be 1-64 characters using letters, digits, '.', '_' or '-'."
            )
        return cleaned


class ChatRequestPayload(BaseModel):
    """Validated user question for the Gemini AI assistant."""

    question: str = Field(..., min_length=1, max_length=1000)

    @field_validator("question")
    @classmethod
    def check_non_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Question cannot be blank.")
        return cleaned


class SlidingWindowRateLimiter:
    """Simple per-client sliding window rate limiter."""

    def __init__(self, max_requests: int = 20, window_seconds: int = 60) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, client_key: str) -> None:
        now = time.monotonic()
        bucket = self._hits[client_key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Rate limit exceeded: max {self.max_requests} requests per {self.window_seconds}s.",
            )
        bucket.append(now)


def _get_offline_timeout() -> int:
    try:
        return max(3, int(os.getenv("OFFLINE_TIMEOUT_SECONDS", "10")))
    except ValueError:
        return 10


def _compute_system_status(
    devices: list[dict[str, Any]],
    active_alerts: list[dict[str, Any]],
) -> str:
    """Determine overall system state deterministically from SQLite state."""
    if not devices:
        return "NO_DATA"

    any_online = any(d["connection_status"] == "ONLINE" for d in devices)
    severities = {a["last_severity"] for a in active_alerts}
    if "CRITICAL" in severities:
        return "CRITICAL"
    if "WARNING" in severities:
        return "WARNING"
    if not any_online:
        return "OFFLINE"
    return "NORMAL"


def create_app(
    db: GasMonitorDatabase | None = None,
    agent: GasMonitorGeminiAgent | None = None,
    offline_timeout_seconds: int | None = None,
) -> FastAPI:
    """Application factory enabling isolated unit and integration testing."""
    database = db or GasMonitorDatabase(thresholds=ThresholdConfig.from_env())
    timeout_sec = (
        offline_timeout_seconds
        if offline_timeout_seconds is not None
        else _get_offline_timeout()
    )
    ai_agent = agent or GasMonitorGeminiAgent(
        database,
        offline_timeout_seconds=timeout_sec,
    )
    chat_limiter = SlidingWindowRateLimiter(
        max_requests=int(os.getenv("CHAT_RATE_LIMIT_PER_MIN", "20")),
        window_seconds=60,
    )
    started_at = utc_now()

    app = FastAPI(
        title="IoT Smart Gas Monitoring System",
        description="FastAPI backend for ESP32 gas telemetry, SQLite storage, dashboard, and Gemini AI analysis.",
        version="1.0.0",
    )

    allowed_origins_env = os.getenv(
        "ALLOWED_ORIGINS",
        "http://localhost:8000,http://127.0.0.1:8000,http://192.168.4.2:8000,http://192.168.4.1",
    )
    allowed_origins = [o.strip() for o in allowed_origins_env.split(",") if o.strip()]
    vercel_url = os.getenv("VERCEL_URL", "").strip()
    if vercel_url:
        allowed_origins.append(f"https://{vercel_url}")

    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-Device-Key"],
    )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        if isinstance(exc, HTTPException):
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": "Internal server error."},
        )

    # When running locally against a remote Postgres DB (e.g. Supabase), offload
    # writes to an ordered background worker so ESP32 HTTPClient never hits read timeouts.
    use_async_ingest = (
        database.backend_name == "postgres"
        and not (os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))
    )
    ingest_queue: queue.Queue[dict[str, Any]] | None = queue.Queue(maxsize=1000) if use_async_ingest else None

    if ingest_queue is not None:
        def _ingest_worker() -> None:
            while True:
                item = ingest_queue.get()
                try:
                    database.insert_sensor_reading(**item)
                except Exception as exc:
                    print(f"[AsyncIngest] Failed to persist reading: {exc}")
                finally:
                    ingest_queue.task_done()

        threading.Thread(target=_ingest_worker, name="supabase-ingest-worker", daemon=True).start()

    # ---------- ESP32 TELEMETRY INGESTION ----------
    @app.post("/sensor-data", status_code=status.HTTP_201_CREATED)
    def ingest_sensor_data(
        payload: SensorDataPayload,
        x_device_key: str | None = Header(default=None, alias="X-Device-Key"),
    ) -> dict[str, Any]:
        expected_device_key = os.getenv("DEVICE_API_KEY", "").strip()
        if expected_device_key:
            provided = (x_device_key or "").strip()
            if not hmac.compare_digest(provided, expected_device_key):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or missing X-Device-Key header.",
                )

        if ingest_queue is not None:
            ts = to_utc_iso()
            reading_kwargs = {
                "methane": payload.methane,
                "hydrogen": payload.hydrogen,
                "temperature": payload.temperature,
                "humidity": payload.humidity,
                "device_id": payload.device_id,
                "timestamp": ts,
            }
            try:
                ingest_queue.put_nowait(reading_kwargs)
            except queue.Full:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Telemetry write queue is full.",
                )
            return {
                "status": "queued",
                "reading": reading_kwargs,
                "alerts_logged": [],
                "units": {
                    "methane": "raw_adc",
                    "hydrogen": "raw_adc",
                    "temperature": "celsius",
                    "humidity": "percent",
                },
            }

        result = database.insert_sensor_reading(
            methane=payload.methane,
            hydrogen=payload.hydrogen,
            temperature=payload.temperature,
            humidity=payload.humidity,
            device_id=payload.device_id,
        )
        return {
            "status": "ok",
            "reading": result["reading"],
            "alerts_logged": result["alerts_logged"],
            "units": {
                "methane": "raw_adc",
                "hydrogen": "raw_adc",
                "temperature": "celsius",
                "humidity": "percent",
            },
        }

    # ---------- DASHBOARD API ENDPOINTS ----------
    @app.get("/api/latest")
    def get_latest(device_id: str | None = Query(default=None)) -> dict[str, Any]:
        devices = database.evaluate_offline_devices(offline_timeout_seconds=timeout_sec)
        latest = database.get_latest_reading(device_id=device_id)
        active_alerts = database.get_active_alert_states(device_id=device_id)

        filtered_devices = (
            [d for d in devices if d["device_id"] == device_id]
            if device_id
            else devices
        )
        system_status = _compute_system_status(filtered_devices, active_alerts)

        return {
            "reading": latest,
            "devices": filtered_devices,
            "active_alerts": active_alerts,
            "system_status": system_status,
            "thresholds": database.thresholds.to_dict(),
            "units": {
                "methane": "raw_adc (0-4095)",
                "hydrogen": "raw_adc (0-4095)",
                "temperature": "°C",
                "humidity": "%",
            },
        }

    @app.get("/api/history")
    def get_history(
        range: str = Query(default="1h", pattern="^(15m|1h|6h|24h|7d|all)$"),
        hours: float | None = Query(default=None, gt=0, le=720),
        limit: int = Query(default=500, ge=1, le=5000),
        device_id: str | None = Query(default=None),
        include_summary: bool = Query(default=True),
    ) -> dict[str, Any]:
        selected_hours = hours if hours is not None else RANGE_TO_HOURS[range]
        readings = database.get_history(
            hours=selected_hours,
            limit=limit,
            device_id=device_id,
        )
        summary = None
        if include_summary:
            start_iso = (
                to_utc_iso(utc_now() - timedelta(hours=selected_hours))
                if selected_hours is not None
                else None
            )
            summary = database.get_period_summary(
                start_iso=start_iso,
                device_id=device_id,
            )
        return {
            "range": range,
            "hours": selected_hours,
            "count": len(readings),
            "readings": readings,
            "summary": summary,
            "thresholds": database.thresholds.to_dict(),
        }

    @app.get("/api/alerts")
    def get_alerts(
        limit: int = Query(default=100, ge=1, le=1000),
        active_only: bool = Query(default=False),
        severity: str | None = Query(default=None),
    ) -> dict[str, Any]:
        database.evaluate_offline_devices(offline_timeout_seconds=timeout_sec)
        alerts = database.get_alerts(
            limit=limit,
            active_only=active_only,
            severity=severity,
        )
        active_states = database.get_active_alert_states()
        return {
            "active_alerts": active_states,
            "alerts": alerts,
            "thresholds": database.thresholds.to_dict(),
        }

    @app.post("/api/alerts/{alert_id}/acknowledge")
    def acknowledge_alert(alert_id: int) -> dict[str, Any]:
        updated = database.acknowledge_alert(alert_id)
        if updated is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Alert {alert_id} not found.",
            )
        return {"status": "ok", "alert": updated}

    @app.get("/api/status")
    def get_status() -> dict[str, Any]:
        now_dt = utc_now()
        devices = database.evaluate_offline_devices(
            offline_timeout_seconds=timeout_sec,
            now=now_dt,
        )
        active_alerts = database.get_active_alert_states()
        latest = database.get_latest_reading()
        system_status = _compute_system_status(devices, active_alerts)
        uptime_seconds = int((now_dt - started_at).total_seconds())

        return {
            "system_status": system_status,
            "offline_timeout_seconds": timeout_sec,
            "server_time_utc": to_utc_iso(now_dt),
            "uptime_seconds": uptime_seconds,
            "devices": devices,
            "latest_timestamp": latest["timestamp"] if latest else None,
            "active_alerts_count": len(active_alerts),
            "thresholds": database.thresholds.to_dict(),
            "gemini": is_gemini_configured(),
            "storage": {
                "backend": database.backend_name,
                "ephemeral": database.is_ephemeral,
            },
        }

    @app.get("/api/reports/summary")
    def get_daily_report_summary(
        device_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        now_dt = utc_now()
        today_start = datetime(now_dt.year, now_dt.month, now_dt.day, tzinfo=timezone.utc)
        yesterday_start = today_start - timedelta(days=1)

        today_summary = database.get_period_summary(
            start_iso=to_utc_iso(today_start),
            end_iso=to_utc_iso(now_dt),
            device_id=device_id,
        )
        yesterday_summary = database.get_period_summary(
            start_iso=to_utc_iso(yesterday_start),
            end_iso=to_utc_iso(today_start),
            device_id=device_id,
        )
        all_time_summary = database.get_period_summary(device_id=device_id)
        return {
            "generated_at_utc": to_utc_iso(now_dt),
            "today_utc": today_summary,
            "yesterday_utc": yesterday_summary,
            "all_time": all_time_summary,
            "thresholds": database.thresholds.to_dict(),
        }

    @app.get("/api/export")
    async def export_csv(
        range: str = Query(default="all", pattern="^(15m|1h|6h|24h|7d|all)$"),
        hours: float | None = Query(default=None, gt=0, le=8760),
        device_id: str | None = Query(default=None),
    ) -> StreamingResponse:
        selected_hours = hours if hours is not None else RANGE_TO_HOURS[range]
        csv_content = database.export_readings_csv(
            hours=selected_hours,
            device_id=device_id,
        )
        stamp = utc_now().strftime("%Y%m%d_%H%M%SZ")
        filename = f"gas_monitor_readings_{range}_{stamp}.csv"
        return StreamingResponse(
            iter([csv_content]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.post("/api/chat")
    async def chat_with_gemini(
        payload: ChatRequestPayload,
        request: Request,
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else "unknown"
        chat_limiter.check(client_host)
        try:
            return await run_in_threadpool(ai_agent.answer_question, payload.question)
        except GeminiConfigError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
        except GeminiServiceError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc

    @app.get("/api/diagnostics")
    def get_diagnostics(
        hours: float = Query(default=24.0, gt=0, le=720),
        device_id: str | None = Query(default=None),
    ) -> dict[str, Any]:
        return compute_research_diagnostics(
            database,
            hours=hours,
            device_id=device_id,
        )

    @app.post("/api/ai/research-report")
    async def generate_ai_research_report(
        request: Request,
        hours: float = Query(default=24.0, gt=0, le=720),
    ) -> dict[str, Any]:
        client_host = request.client.host if request.client else "unknown"
        chat_limiter.check(client_host)
        try:
            return await run_in_threadpool(ai_agent.generate_research_report, hours)
        except GeminiConfigError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from exc
        except GeminiServiceError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=str(exc),
            ) from exc

    # ---------- STATIC DASHBOARD SERVING (NEVER EXPOSES data/ OR .env) ----------
    @app.get("/", include_in_schema=False)
    async def serve_dashboard_index() -> FileResponse:
        index_path = DASHBOARD_DIR / "index.html"
        if not index_path.is_file():
            raise HTTPException(status_code=404, detail="Dashboard index.html not found.")
        return FileResponse(index_path)

    @app.get("/style.css", include_in_schema=False)
    async def serve_dashboard_css() -> FileResponse:
        css_path = DASHBOARD_DIR / "style.css"
        if not css_path.is_file():
            raise HTTPException(status_code=404, detail="style.css not found.")
        return FileResponse(css_path, media_type="text/css")

    @app.get("/script.js", include_in_schema=False)
    async def serve_dashboard_js() -> FileResponse:
        js_path = DASHBOARD_DIR / "script.js"
        if not js_path.is_file():
            raise HTTPException(status_code=404, detail="script.js not found.")
        return FileResponse(js_path, media_type="application/javascript")

    return app


app = None if ("pytest" in sys.modules or os.getenv("PYTEST_CURRENT_TEST")) else create_app()
