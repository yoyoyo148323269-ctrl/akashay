"""Automated tests for SQLite persistence, FastAPI endpoints, alerts, CSV export, and Gemini agent."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.database import (
    GasMonitorDatabase,
    ThresholdConfig,
    _sanitize_postgres_url,
    to_utc_iso,
    utc_now,
)
from backend.gemini_agent import (
    GasMonitorGeminiAgent,
    GeminiConfigError,
    build_telemetry_context,
)


def _make_test_env(tmp_path: Path, offline_timeout_seconds: int = 10):
    db_file = tmp_path / "test_gas_monitor.db"
    db = GasMonitorDatabase(db_path=db_file, thresholds=ThresholdConfig())
    agent = GasMonitorGeminiAgent(db, offline_timeout_seconds=offline_timeout_seconds)
    app = create_app(db=db, agent=agent, offline_timeout_seconds=offline_timeout_seconds)
    client = TestClient(app)
    return db, agent, client


def test_database_schema_and_indexes(tmp_path: Path) -> None:
    db_file = tmp_path / "schema_check.db"
    GasMonitorDatabase(db_path=db_file)
    assert db_file.exists()

    conn = sqlite3.connect(str(db_file))
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table';"
        ).fetchall()
    }
    indexes = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index';"
        ).fetchall()
    }
    conn.close()

    assert {"sensor_readings", "alerts", "device_status", "alert_states"}.issubset(tables)
    assert "idx_sensor_readings_timestamp" in indexes
    assert "idx_sensor_readings_device_id" in indexes


def test_sensor_data_ingestion_and_latest_history(tmp_path: Path) -> None:
    db, _, client = _make_test_env(tmp_path)

    resp1 = client.post(
        "/sensor-data",
        json={
            "device_id": "esp32-gas-01",
            "methane": 850,
            "hydrogen": 920,
            "temperature": 29.4,
            "humidity": 58.2,
        },
    )
    assert resp1.status_code == 201
    body1 = resp1.json()
    assert body1["reading"]["methane"] == 850
    assert body1["alerts_logged"] == []

    # Null DHT11 readings (NAN on ESP32) must be accepted cleanly
    resp2 = client.post(
        "/sensor-data",
        json={
            "device_id": "esp32-gas-01",
            "methane": 870,
            "hydrogen": 940,
            "temperature": None,
            "humidity": None,
        },
    )
    assert resp2.status_code == 201

    # Invalid ADC out of 12-bit range must be rejected
    bad_resp = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 5000, "hydrogen": 100},
    )
    assert bad_resp.status_code == 422

    latest = client.get("/api/latest").json()
    assert latest["reading"]["methane"] == 870
    assert latest["reading"]["temperature"] is None
    assert latest["system_status"] == "NORMAL"

    history = client.get("/api/history?range=1h").json()
    assert history["count"] == 2
    assert history["readings"][0]["methane"] == 850
    assert history["readings"][1]["methane"] == 870


def test_alert_transitions_deduplication_recovery_and_ack(tmp_path: Path) -> None:
    _, _, client = _make_test_env(tmp_path)

    # 1. Cross Hydrogen warning threshold (2200) -> 1 WARNING alert
    r1 = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 600, "hydrogen": 2350, "temperature": 31.0, "humidity": 50.0},
    )
    assert len(r1.json()["alerts_logged"]) == 1
    assert r1.json()["alerts_logged"][0]["severity"] == "WARNING"

    # 2. Repeated reading at WARNING level -> NO duplicate alert logged
    r2 = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 610, "hydrogen": 2400, "temperature": 31.2, "humidity": 50.1},
    )
    assert r2.json()["alerts_logged"] == []

    # 3. Escalate to CRITICAL (>= 2800) -> 1 SEVERITY_CHANGED alert
    r3 = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 615, "hydrogen": 2900, "temperature": 31.5, "humidity": 50.5},
    )
    assert len(r3.json()["alerts_logged"]) == 1
    assert r3.json()["alerts_logged"][0]["severity"] == "CRITICAL"

    # 4. Recover below 2200 -> 1 RECOVERY alert
    r4 = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 605, "hydrogen": 1800, "temperature": 31.0, "humidity": 50.0},
    )
    assert len(r4.json()["alerts_logged"]) == 1
    assert r4.json()["alerts_logged"][0]["severity"] == "RECOVERY"

    alerts_resp = client.get("/api/alerts").json()
    assert alerts_resp["active_alerts"] == []
    assert len(alerts_resp["alerts"]) == 3

    first_alert_id = alerts_resp["alerts"][0]["id"]
    ack_resp = client.post(f"/api/alerts/{first_alert_id}/acknowledge")
    assert ack_resp.status_code == 200
    assert ack_resp.json()["alert"]["acknowledged"] == 1


def test_offline_detection_and_reconnection_alert(tmp_path: Path) -> None:
    db, _, client = _make_test_env(tmp_path, offline_timeout_seconds=10)
    old_ts = to_utc_iso(utc_now() - timedelta(seconds=30))
    db.insert_sensor_reading(
        methane=700,
        hydrogen=800,
        temperature=27.0,
        humidity=55.0,
        device_id="esp32-gas-01",
        timestamp=old_ts,
    )

    status_resp = client.get("/api/status").json()
    assert status_resp["system_status"] == "OFFLINE"
    assert status_resp["devices"][0]["connection_status"] == "OFFLINE"

    # Reconnect with a fresh reading
    rec_resp = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 710, "hydrogen": 810, "temperature": 27.1, "humidity": 55.2},
    )
    assert rec_resp.status_code == 201
    logged = rec_resp.json()["alerts_logged"]
    assert any(a["sensor_name"] == "esp32_connection" and a["severity"] == "RECOVERY" for a in logged)


def test_csv_export_and_backup_and_static_security(tmp_path: Path) -> None:
    db, _, client = _make_test_env(tmp_path)
    client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 900, "hydrogen": 1000, "temperature": 28.5, "humidity": 60.0},
    )

    csv_resp = client.get("/api/export?range=all")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "methane_raw_adc,hydrogen_raw_adc,temperature_c,humidity_pct" in csv_resp.text
    assert "esp32-gas-01,900,1000,28.5,60.0" in csv_resp.text

    backup_path = db.backup_database(tmp_path / "backups")
    assert backup_path.exists()
    assert backup_path.stat().st_size > 0

    # Dashboard serves HTML/CSS/JS, while sensitive files are never exposed
    assert client.get("/").status_code == 200
    assert client.get("/style.css").status_code == 200
    assert client.get("/script.js").status_code == 200
    assert client.get("/data/gas_monitor.db").status_code == 404
    assert client.get("/backend/.env").status_code == 404


def test_gemini_agent_grounding_and_missing_key_handling(tmp_path: Path, monkeypatch) -> None:
    db, agent, client = _make_test_env(tmp_path)
    db.insert_sensor_reading(
        methane=1111,
        hydrogen=2450,
        temperature=33.5,
        humidity=62.0,
        device_id="esp32-gas-01",
    )

    context = build_telemetry_context(db)
    assert context["latest_reading"]["hydrogen"] == 2450
    assert context["today_utc_summary"]["hydrogen"]["max"] == 2450

    monkeypatch.setenv("GEMINI_API_KEY", "")
    chat_err = client.post("/api/chat", json={"question": "What is the current status?"})
    assert chat_err.status_code == 503

    monkeypatch.setenv("GEMINI_API_KEY", "fake-test-key-for-mock")
    mock_genai = MagicMock()
    mock_instance = mock_genai.Client.return_value
    mock_instance.models.generate_content.return_value.text = (
        "Hydrogen is currently 2450 raw ADC (WARNING, above 2200)."
    )
    mock_types = MagicMock()
    with (
        patch("backend.gemini_agent.genai", mock_genai),
        patch("backend.gemini_agent.types", mock_types),
    ):
        ok_resp = client.post("/api/chat", json={"question": "What is the current status?"})
        assert ok_resp.status_code == 200
        assert "2450 raw ADC" in ok_resp.json()["answer"]
        sent_contents = mock_instance.models.generate_content.call_args.kwargs["contents"]
        assert "2450" in sent_contents
        assert "fake-test-key-for-mock" not in ok_resp.text

        report_resp = client.post("/api/ai/research-report?hours=24")
        assert report_resp.status_code == 200
        assert "report" in report_resp.json()
        assert "diagnostics" in report_resp.json()

    diag_resp = client.get("/api/diagnostics?hours=24")
    assert diag_resp.status_code == 200
    assert diag_resp.json()["sample_count"] == 1
    assert diag_resp.json()["threshold_headroom"]["hydrogen_pct_of_warning"] > 100.0


def test_device_api_key_enforcement_and_status_storage(tmp_path: Path, monkeypatch) -> None:
    _, _, client = _make_test_env(tmp_path)

    status_resp = client.get("/api/status").json()
    assert status_resp["storage"]["backend"] == "sqlite"
    assert status_resp["storage"]["ephemeral"] is False

    monkeypatch.setenv("DEVICE_API_KEY", "super-secret-device-token")
    unauth = client.post(
        "/sensor-data",
        json={"device_id": "esp32-gas-01", "methane": 500, "hydrogen": 600},
    )
    assert unauth.status_code == 401

    auth = client.post(
        "/sensor-data",
        headers={"X-Device-Key": "super-secret-device-token"},
        json={"device_id": "esp32-gas-01", "methane": 500, "hydrogen": 600},
    )
    assert auth.status_code == 201


def test_postgres_url_sanitization() -> None:
    raw = "postgres://user:pass@pooler.supabase.com:6543/postgres?sslmode=require&supa=base-pooler.x&pgbouncer=true"
    cleaned = _sanitize_postgres_url(raw)
    assert "sslmode=require" in cleaned
    assert "supa=" not in cleaned
    assert "pgbouncer=" not in cleaned
