"""Database persistence layer supporting local SQLite and Supabase PostgreSQL."""

from __future__ import annotations

import argparse
import csv
import io
import os
import queue
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - optional unless DATABASE_URL is configured
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "gas_monitor.db"
VERCEL_TMP_DB_PATH = Path("/tmp/gas_monitor.db")
DEFAULT_BACKUP_DIR = PROJECT_ROOT / "data" / "backups"


@dataclass(frozen=True)
class ThresholdConfig:
    """Deterministic safety thresholds aligned with ESP32 firmware defaults."""

    methane_warning: int = 2200
    methane_critical: int = 2800
    hydrogen_warning: int = 2200
    hydrogen_critical: int = 2800
    temperature_warning: float = 50.0
    temperature_critical: float = 60.0

    @classmethod
    def from_env(cls) -> "ThresholdConfig":
        """Load threshold configuration from environment variables with safe defaults."""
        return cls(
            methane_warning=int(os.getenv("METHANE_THRESHOLD", "2200")),
            methane_critical=int(os.getenv("METHANE_CRITICAL_THRESHOLD", "2800")),
            hydrogen_warning=int(os.getenv("HYDROGEN_THRESHOLD", "2200")),
            hydrogen_critical=int(os.getenv("HYDROGEN_CRITICAL_THRESHOLD", "2800")),
            temperature_warning=float(os.getenv("TEMP_THRESHOLD", "50.0")),
            temperature_critical=float(os.getenv("TEMP_CRITICAL_THRESHOLD", "60.0")),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "methane": {
                "warning": self.methane_warning,
                "critical": self.methane_critical,
                "unit": "raw_adc",
            },
            "hydrogen": {
                "warning": self.hydrogen_warning,
                "critical": self.hydrogen_critical,
                "unit": "raw_adc",
            },
            "temperature": {
                "warning": self.temperature_warning,
                "critical": self.temperature_critical,
                "unit": "celsius",
            },
        }


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def to_utc_iso(dt: datetime | None = None) -> str:
    """Format a datetime in canonical sortable UTC ISO-8601 format."""
    target = dt if dt is not None else utc_now()
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    else:
        target = target.astimezone(timezone.utc)
    return target.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc_iso(ts: str) -> datetime:
    """Parse canonical UTC ISO-8601 timestamp strings."""
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sanitize_csv_cell(value: Any) -> Any:
    """Neutralize spreadsheet formula prefixes in exported string cells."""
    if isinstance(value, str) and value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{value}"
    return value


def _sanitize_postgres_url(raw_url: str) -> str:
    """Strip non-libpq query params (e.g. Prisma/Vercel ?supa= or ?pgbouncer=) from Postgres URIs."""
    parsed = urlparse(raw_url)
    if not parsed.query:
        return raw_url
    ignored_keys = {"supa", "pgbouncer", "connection_limit", "pool_timeout"}
    kept = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k.lower() not in ignored_keys]
    return urlunparse(parsed._replace(query=urlencode(kept)))


def _resolve_postgres_url() -> str:
    """Look up Postgres connection string across common local, Vercel, and Supabase env var names."""
    candidate_vars = (
        "DATABASE_URL",
        "POSTGRES_URL",
        "POSTGRES_PRISMA_URL",
        "STORAGE_DATABASE_URL",
        "STORAGE_POSTGRES_URL",
        "SUPABASE_DB_URL",
        "POSTGRES_URL_NON_POOLING",
    )
    for var in candidate_vars:
        val = os.getenv(var, "").strip()
        if val.startswith(("postgres://", "postgresql://")):
            return _sanitize_postgres_url(val)
    return ""


class GasMonitorDatabase:
    """Unified repository supporting SQLite (local) and PostgreSQL/Supabase (cloud)."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        thresholds: ThresholdConfig | None = None,
        database_url: str | None = None,
    ) -> None:
        self.thresholds = thresholds or ThresholdConfig.from_env()
        raw_url = (
            _sanitize_postgres_url(database_url.strip())
            if database_url is not None and database_url.strip().startswith(("postgres://", "postgresql://"))
            else ("" if database_url is not None else _resolve_postgres_url())
        )
        if db_path is not None:
            raw_url = ""

        self.database_url = raw_url
        self.backend_name = "postgres" if raw_url.startswith(("postgres://", "postgresql://")) else "sqlite"
        # Strictly cap pooled Postgres connections (1 on serverless Vercel, 2 locally)
        # so we never exhaust Supabase pooler limits under concurrent worker threads.
        pool_size = 1 if is_vercel else 2
        self._pg_pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=pool_size)

        is_vercel = bool(os.getenv("VERCEL") or os.getenv("VERCEL_ENV"))
        if self.backend_name == "sqlite":
            env_path = os.getenv("DATABASE_PATH", "").strip()
            if db_path is not None:
                resolved = Path(db_path)
                self.is_ephemeral = False
            elif env_path:
                resolved = Path(env_path)
                self.is_ephemeral = is_vercel and str(resolved).startswith("/tmp")
            elif is_vercel:
                resolved = VERCEL_TMP_DB_PATH
                self.is_ephemeral = True
            else:
                resolved = DEFAULT_DB_PATH
                self.is_ephemeral = False
            self.db_path = resolved
        else:
            self.db_path = DEFAULT_DB_PATH
            self.is_ephemeral = False
            if psycopg is None:
                raise RuntimeError(
                    "DATABASE_URL is configured for PostgreSQL/Supabase, "
                    "but psycopg is not installed. Run: pip install psycopg[binary]"
                )

        self.init_db()

    def _adapt_sql(self, sql: str) -> str:
        """Translate SQLite '?' placeholders to PostgreSQL '%s' when using Postgres."""
        if self.backend_name == "postgres":
            return sql.replace("?", "%s")
        return sql

    def _execute(self, conn: Any, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> Any:
        return conn.execute(self._adapt_sql(sql), params)

    def _insert_returning_id(
        self,
        conn: Any,
        sql: str,
        params: tuple[Any, ...] | list[Any],
    ) -> int:
        if self.backend_name == "postgres":
            row = conn.execute(self._adapt_sql(f"{sql.rstrip(';')} RETURNING id;"), params).fetchone()
            return int(row["id"])
        cursor = conn.execute(sql, params)
        return int(cursor.lastrowid)

    @contextmanager
    def connect(self) -> Iterator[Any]:
        """Open a configured SQLite or PostgreSQL connection."""
        if self.backend_name == "postgres":
            conn = None
            try:
                conn = self._pg_pool.get_nowait()
                if conn.closed or getattr(conn, "broken", False):
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
            except queue.Empty:
                conn = None

            if conn is None:
                conn = psycopg.connect(
                    self.database_url,
                    row_factory=dict_row,
                    autocommit=True,
                    connect_timeout=5,
                    prepare_threshold=None,
                )

            broken = False
            try:
                yield conn
            except Exception:
                broken = True
                raise
            finally:
                if broken or conn.closed or getattr(conn, "broken", False):
                    try:
                        if not conn.closed:
                            conn.close()
                    except Exception:
                        pass
                else:
                    try:
                        self._pg_pool.put_nowait(conn)
                    except queue.Full:
                        try:
                            conn.close()
                        except Exception:
                            pass
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=10.0,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute("PRAGMA busy_timeout=5000;")
                conn.execute("PRAGMA foreign_keys=ON;")
                yield conn
            finally:
                conn.close()

    def init_db(self) -> None:
        """Create required tables and indexes if they do not already exist."""
        pk_def = "SERIAL PRIMARY KEY" if self.backend_name == "postgres" else "INTEGER PRIMARY KEY AUTOINCREMENT"
        float_def = "DOUBLE PRECISION" if self.backend_name == "postgres" else "REAL"

        with self.connect() as conn:
            conn.execute("BEGIN;")
            try:
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS sensor_readings (
                        id {pk_def},
                        timestamp TEXT NOT NULL,
                        methane INTEGER NOT NULL,
                        hydrogen INTEGER NOT NULL,
                        temperature {float_def},
                        humidity {float_def},
                        device_id TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS alerts (
                        id {pk_def},
                        timestamp TEXT NOT NULL,
                        sensor_name TEXT NOT NULL,
                        reading {float_def},
                        threshold {float_def},
                        severity TEXT NOT NULL,
                        message TEXT NOT NULL,
                        device_id TEXT NOT NULL DEFAULT 'esp32-gas-01',
                        event_type TEXT NOT NULL DEFAULT 'TRIGGERED',
                        acknowledged INTEGER NOT NULL DEFAULT 0,
                        acknowledged_at TEXT
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS device_status (
                        device_id TEXT PRIMARY KEY,
                        last_seen TEXT NOT NULL,
                        connection_status TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS alert_states (
                        device_id TEXT NOT NULL,
                        sensor_name TEXT NOT NULL,
                        is_active INTEGER NOT NULL DEFAULT 0,
                        last_severity TEXT,
                        last_reading {float_def},
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (device_id, sensor_name)
                    );
                    """
                )

                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sensor_readings_timestamp "
                    "ON sensor_readings(timestamp);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sensor_readings_device_id "
                    "ON sensor_readings(device_id);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_sensor_readings_device_ts "
                    "ON sensor_readings(device_id, timestamp);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_alerts_timestamp "
                    "ON alerts(timestamp);"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_alerts_sensor_name "
                    "ON alerts(sensor_name);"
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def _record_threshold_transition(
        self,
        conn: Any,
        *,
        device_id: str,
        sensor_name: str,
        reading: float | None,
        warning_threshold: float,
        critical_threshold: float,
        unit_label: str,
        timestamp: str,
    ) -> dict[str, Any] | None:
        """Log alert only on state transitions, severity changes, or recovery."""
        if reading is None:
            return None

        state_row = self._execute(
            conn,
            """
            SELECT is_active, last_severity
            FROM alert_states
            WHERE device_id = ? AND sensor_name = ?;
            """,
            (device_id, sensor_name),
        ).fetchone()

        was_active = bool(state_row["is_active"]) if state_row else False
        prev_severity = state_row["last_severity"] if state_row else None

        if reading > warning_threshold:
            new_severity = "CRITICAL" if reading >= critical_threshold else "WARNING"
            threshold_used = (
                critical_threshold if new_severity == "CRITICAL" else warning_threshold
            )

            if not was_active or prev_severity != new_severity:
                event_type = "TRIGGERED" if not was_active else "SEVERITY_CHANGED"
                message = (
                    f"{sensor_name.capitalize()} reading ({reading:g} {unit_label}) "
                    f"exceeded {new_severity.lower()} threshold ({threshold_used:g} {unit_label}) "
                    f"on {device_id}."
                )
                alert_id = self._insert_returning_id(
                    conn,
                    """
                    INSERT INTO alerts (
                        timestamp, sensor_name, reading, threshold,
                        severity, message, device_id, event_type
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        timestamp,
                        sensor_name,
                        reading,
                        threshold_used,
                        new_severity,
                        message,
                        device_id,
                        event_type,
                    ),
                )
                self._execute(
                    conn,
                    """
                    INSERT INTO alert_states (
                        device_id, sensor_name, is_active, last_severity, last_reading, updated_at
                    )
                    VALUES (?, ?, 1, ?, ?, ?)
                    ON CONFLICT(device_id, sensor_name) DO UPDATE SET
                        is_active = excluded.is_active,
                        last_severity = excluded.last_severity,
                        last_reading = excluded.last_reading,
                        updated_at = excluded.updated_at;
                    """,
                    (device_id, sensor_name, new_severity, reading, timestamp),
                )
                return {
                    "id": alert_id,
                    "timestamp": timestamp,
                    "sensor_name": sensor_name,
                    "reading": reading,
                    "threshold": threshold_used,
                    "severity": new_severity,
                    "event_type": event_type,
                    "message": message,
                    "device_id": device_id,
                }

            self._execute(
                conn,
                """
                UPDATE alert_states
                SET last_reading = ?, updated_at = ?
                WHERE device_id = ? AND sensor_name = ?;
                """,
                (reading, timestamp, device_id, sensor_name),
            )
            return None

        if was_active:
            message = (
                f"{sensor_name.capitalize()} reading recovered to {reading:g} {unit_label} "
                f"(within threshold {warning_threshold:g} {unit_label}) on {device_id}."
            )
            alert_id = self._insert_returning_id(
                conn,
                """
                INSERT INTO alerts (
                    timestamp, sensor_name, reading, threshold,
                    severity, message, device_id, event_type
                )
                VALUES (?, ?, ?, ?, 'RECOVERY', ?, ?, 'RECOVERED')
                """,
                (
                    timestamp,
                    sensor_name,
                    reading,
                    warning_threshold,
                    message,
                    device_id,
                ),
            )
            self._execute(
                conn,
                """
                INSERT INTO alert_states (
                    device_id, sensor_name, is_active, last_severity, last_reading, updated_at
                )
                VALUES (?, ?, 0, 'RECOVERY', ?, ?)
                ON CONFLICT(device_id, sensor_name) DO UPDATE SET
                    is_active = excluded.is_active,
                    last_severity = excluded.last_severity,
                    last_reading = excluded.last_reading,
                    updated_at = excluded.updated_at;
                """,
                (device_id, sensor_name, reading, timestamp),
            )
            return {
                "id": alert_id,
                "timestamp": timestamp,
                "sensor_name": sensor_name,
                "reading": reading,
                "threshold": warning_threshold,
                "severity": "RECOVERY",
                "event_type": "RECOVERED",
                "message": message,
                "device_id": device_id,
            }

        return None

    def insert_sensor_reading(
        self,
        *,
        methane: int,
        hydrogen: int,
        temperature: float | None,
        humidity: float | None,
        device_id: str,
        timestamp: str | None = None,
    ) -> dict[str, Any]:
        """Store a sensor reading, update device status, and evaluate threshold transitions."""
        ts = timestamp or to_utc_iso()
        triggered_alerts: list[dict[str, Any]] = []

        with self.connect() as conn:
            conn.execute("BEGIN;")
            try:
                reading_id = self._insert_returning_id(
                    conn,
                    """
                    INSERT INTO sensor_readings (
                        timestamp, methane, hydrogen, temperature, humidity, device_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (ts, methane, hydrogen, temperature, humidity, device_id),
                )

                prev_device = self._execute(
                    conn,
                    "SELECT connection_status FROM device_status WHERE device_id = ?;",
                    (device_id,),
                ).fetchone()

                self._execute(
                    conn,
                    """
                    INSERT INTO device_status (device_id, last_seen, connection_status)
                    VALUES (?, ?, 'ONLINE')
                    ON CONFLICT(device_id) DO UPDATE SET
                        last_seen = excluded.last_seen,
                        connection_status = 'ONLINE';
                    """,
                    (device_id, ts),
                )

                if prev_device and prev_device["connection_status"] == "OFFLINE":
                    msg = f"Device {device_id} reconnected and resumed telemetry."
                    alert_id = self._insert_returning_id(
                        conn,
                        """
                        INSERT INTO alerts (
                            timestamp, sensor_name, reading, threshold,
                            severity, message, device_id, event_type
                        )
                        VALUES (?, 'esp32_connection', NULL, NULL, 'RECOVERY', ?, ?, 'RECOVERED')
                        """,
                        (ts, msg, device_id),
                    )
                    triggered_alerts.append(
                        {
                            "id": alert_id,
                            "timestamp": ts,
                            "sensor_name": "esp32_connection",
                            "reading": None,
                            "threshold": None,
                            "severity": "RECOVERY",
                            "event_type": "RECOVERED",
                            "message": msg,
                            "device_id": device_id,
                        }
                    )

                checks = [
                    (
                        "hydrogen",
                        float(hydrogen),
                        float(self.thresholds.hydrogen_warning),
                        float(self.thresholds.hydrogen_critical),
                        "raw ADC",
                    ),
                    (
                        "methane",
                        float(methane),
                        float(self.thresholds.methane_warning),
                        float(self.thresholds.methane_critical),
                        "raw ADC",
                    ),
                    (
                        "temperature",
                        float(temperature) if temperature is not None else None,
                        float(self.thresholds.temperature_warning),
                        float(self.thresholds.temperature_critical),
                        "C",
                    ),
                ]

                for sensor_name, value, warn_t, crit_t, unit in checks:
                    alert_event = self._record_threshold_transition(
                        conn,
                        device_id=device_id,
                        sensor_name=sensor_name,
                        reading=value,
                        warning_threshold=warn_t,
                        critical_threshold=crit_t,
                        unit_label=unit,
                        timestamp=ts,
                    )
                    if alert_event is not None:
                        triggered_alerts.append(alert_event)

                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return {
            "reading": {
                "id": reading_id,
                "timestamp": ts,
                "methane": methane,
                "hydrogen": hydrogen,
                "temperature": temperature,
                "humidity": humidity,
                "device_id": device_id,
            },
            "alerts_logged": triggered_alerts,
        }

    def evaluate_offline_devices(
        self,
        offline_timeout_seconds: int = 10,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Mark devices OFFLINE if no reading arrived within offline_timeout_seconds."""
        current_dt = now or utc_now()
        current_iso = to_utc_iso(current_dt)
        devices: list[dict[str, Any]] = []

        with self.connect() as conn:
            conn.execute("BEGIN;")
            try:
                rows = self._execute(
                    conn,
                    "SELECT device_id, last_seen, connection_status FROM device_status ORDER BY device_id;",
                ).fetchall()

                for row in rows:
                    last_seen_dt = parse_utc_iso(row["last_seen"])
                    elapsed = (current_dt - last_seen_dt).total_seconds()
                    is_offline = elapsed > offline_timeout_seconds
                    new_status = "OFFLINE" if is_offline else "ONLINE"

                    if row["connection_status"] == "ONLINE" and new_status == "OFFLINE":
                        self._execute(
                            conn,
                            "UPDATE device_status SET connection_status = 'OFFLINE' WHERE device_id = ?;",
                            (row["device_id"],),
                        )
                        msg = (
                            f"Device {row['device_id']} went offline "
                            f"(no telemetry for {int(elapsed)}s; timeout={offline_timeout_seconds}s)."
                        )
                        self._execute(
                            conn,
                            """
                            INSERT INTO alerts (
                                timestamp, sensor_name, reading, threshold,
                                severity, message, device_id, event_type
                            )
                            VALUES (?, 'esp32_connection', ?, ?, 'WARNING', ?, ?, 'TRIGGERED');
                            """,
                            (
                                current_iso,
                                round(elapsed, 1),
                                float(offline_timeout_seconds),
                                msg,
                                row["device_id"],
                            ),
                        )

                    devices.append(
                        {
                            "device_id": row["device_id"],
                            "last_seen": row["last_seen"],
                            "connection_status": new_status,
                            "seconds_since_last_seen": round(max(elapsed, 0.0), 1),
                        }
                    )

                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return devices

    def get_latest_reading(self, device_id: str | None = None) -> dict[str, Any] | None:
        """Return the most recent sensor reading."""
        with self.connect() as conn:
            if device_id:
                row = self._execute(
                    conn,
                    """
                    SELECT id, timestamp, methane, hydrogen, temperature, humidity, device_id
                    FROM sensor_readings
                    WHERE device_id = ?
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1;
                    """,
                    (device_id,),
                ).fetchone()
            else:
                row = self._execute(
                    conn,
                    """
                    SELECT id, timestamp, methane, hydrogen, temperature, humidity, device_id
                    FROM sensor_readings
                    ORDER BY timestamp DESC, id DESC
                    LIMIT 1;
                    """,
                ).fetchone()
            return dict(row) if row else None

    def get_history(
        self,
        *,
        hours: float | None = 24.0,
        limit: int = 500,
        device_id: str | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return historical readings in chronological order."""
        clauses: list[str] = []
        params: list[Any] = []

        if start_iso:
            clauses.append("timestamp >= ?")
            params.append(start_iso)
        elif hours is not None:
            cutoff = to_utc_iso(utc_now() - timedelta(hours=hours))
            clauses.append("timestamp >= ?")
            params.append(cutoff)

        if end_iso:
            clauses.append("timestamp <= ?")
            params.append(end_iso)

        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 5000))

        query = f"""
            SELECT id, timestamp, methane, hydrogen, temperature, humidity, device_id
            FROM (
                SELECT id, timestamp, methane, hydrogen, temperature, humidity, device_id
                FROM sensor_readings
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                LIMIT ?
            ) AS recent_rows
            ORDER BY timestamp ASC, id ASC;
        """
        params.append(safe_limit)

        with self.connect() as conn:
            rows = self._execute(conn, query, params).fetchall()
            return [dict(r) for r in rows]

    def get_period_summary(
        self,
        *,
        start_iso: str | None = None,
        end_iso: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute aggregate statistics (count, min, max, avg) and alert summary for a period."""
        clauses: list[str] = []
        params: list[Any] = []

        if start_iso:
            clauses.append("timestamp >= ?")
            params.append(start_iso)
        if end_iso:
            clauses.append("timestamp <= ?")
            params.append(end_iso)
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self.connect() as conn:
            agg = self._execute(
                conn,
                f"""
                SELECT
                    COUNT(*) AS count,
                    MIN(timestamp) AS first_timestamp,
                    MAX(timestamp) AS last_timestamp,
                    MIN(methane) AS min_methane,
                    MAX(methane) AS max_methane,
                    AVG(methane) AS avg_methane,
                    MIN(hydrogen) AS min_hydrogen,
                    MAX(hydrogen) AS max_hydrogen,
                    AVG(hydrogen) AS avg_hydrogen,
                    MIN(temperature) AS min_temperature,
                    MAX(temperature) AS max_temperature,
                    AVG(temperature) AS avg_temperature,
                    MIN(humidity) AS min_humidity,
                    MAX(humidity) AS max_humidity,
                    AVG(humidity) AS avg_humidity
                FROM sensor_readings
                {where_sql};
                """,
                params,
            ).fetchone()

            def _peak_ts(column: str, order: str = "DESC") -> str | None:
                extra = f" AND {column} IS NOT NULL" if clauses else f"WHERE {column} IS NOT NULL"
                row = self._execute(
                    conn,
                    f"""
                    SELECT timestamp
                    FROM sensor_readings
                    {where_sql}{extra}
                    ORDER BY {column} {order}, timestamp DESC
                    LIMIT 1;
                    """,
                    params,
                ).fetchone()
                return row["timestamp"] if row else None

            alert_rows = self._execute(
                conn,
                f"""
                SELECT severity, COUNT(*) AS total
                FROM alerts
                {where_sql}
                GROUP BY severity;
                """,
                params,
            ).fetchall()

            alert_summary = {r["severity"]: r["total"] for r in alert_rows}
            peak_timestamps = {
                "methane": _peak_ts("methane", "DESC"),
                "hydrogen": _peak_ts("hydrogen", "DESC"),
                "temperature": _peak_ts("temperature", "DESC"),
                "humidity": _peak_ts("humidity", "DESC"),
            }

        def _round_opt(val: Any, digits: int = 2) -> float | None:
            return round(float(val), digits) if val is not None else None

        return {
            "count": int(agg["count"]) if agg else 0,
            "first_timestamp": agg["first_timestamp"] if agg else None,
            "last_timestamp": agg["last_timestamp"] if agg else None,
            "methane": {
                "min": agg["min_methane"],
                "max": agg["max_methane"],
                "avg": _round_opt(agg["avg_methane"], 1),
                "max_timestamp": peak_timestamps["methane"],
                "unit": "raw_adc",
            },
            "hydrogen": {
                "min": agg["min_hydrogen"],
                "max": agg["max_hydrogen"],
                "avg": _round_opt(agg["avg_hydrogen"], 1),
                "max_timestamp": peak_timestamps["hydrogen"],
                "unit": "raw_adc",
            },
            "temperature": {
                "min": _round_opt(agg["min_temperature"], 1),
                "max": _round_opt(agg["max_temperature"], 1),
                "avg": _round_opt(agg["avg_temperature"], 2),
                "max_timestamp": peak_timestamps["temperature"],
                "unit": "celsius",
            },
            "humidity": {
                "min": _round_opt(agg["min_humidity"], 1),
                "max": _round_opt(agg["max_humidity"], 1),
                "avg": _round_opt(agg["avg_humidity"], 2),
                "max_timestamp": peak_timestamps["humidity"],
                "unit": "percent",
            },
            "alert_summary": alert_summary,
        }

    def get_trend_analysis(
        self,
        *,
        hours: float = 24.0,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        """Compute directional trends (rising/falling/stable) by splitting the period in halves."""
        now_dt = utc_now()
        start_dt = now_dt - timedelta(hours=hours)
        mid_dt = start_dt + timedelta(hours=hours / 2.0)

        first_half = self.get_period_summary(
            start_iso=to_utc_iso(start_dt),
            end_iso=to_utc_iso(mid_dt),
            device_id=device_id,
        )
        second_half = self.get_period_summary(
            start_iso=to_utc_iso(mid_dt),
            end_iso=to_utc_iso(now_dt),
            device_id=device_id,
        )
        overall = self.get_period_summary(
            start_iso=to_utc_iso(start_dt),
            end_iso=to_utc_iso(now_dt),
            device_id=device_id,
        )

        def _direction(metric: str, deadband: float) -> dict[str, Any]:
            a1 = first_half[metric]["avg"]
            a2 = second_half[metric]["avg"]
            if a1 is None or a2 is None:
                return {"direction": "insufficient_data", "delta": None}
            delta = round(a2 - a1, 2)
            if delta > deadband:
                direction = "rising"
            elif delta < -deadband:
                direction = "falling"
            else:
                direction = "stable"
            return {
                "direction": direction,
                "first_half_avg": a1,
                "second_half_avg": a2,
                "delta": delta,
            }

        return {
            "window_hours": hours,
            "overall": overall,
            "trends": {
                "methane": _direction("methane", 25.0),
                "hydrogen": _direction("hydrogen", 25.0),
                "temperature": _direction("temperature", 0.5),
                "humidity": _direction("humidity", 1.5),
            },
        }

    def get_alerts(
        self,
        *,
        limit: int = 100,
        active_only: bool = False,
        severity: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve alert events ordered newest-first."""
        clauses: list[str] = []
        params: list[Any] = []

        if active_only:
            clauses.append("acknowledged = 0 AND severity != 'RECOVERY'")
        if severity:
            clauses.append("UPPER(severity) = UPPER(?)")
            params.append(severity)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        safe_limit = max(1, min(limit, 1000))
        params.append(safe_limit)

        with self.connect() as conn:
            rows = self._execute(
                conn,
                f"""
                SELECT
                    id, timestamp, sensor_name, reading, threshold,
                    severity, message, device_id, event_type,
                    acknowledged, acknowledged_at
                FROM alerts
                {where_sql}
                ORDER BY timestamp DESC, id DESC
                LIMIT ?;
                """,
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def get_active_alert_states(self, device_id: str | None = None) -> list[dict[str, Any]]:
        """Return currently active threshold breaches tracked in alert_states."""
        with self.connect() as conn:
            if device_id:
                rows = self._execute(
                    conn,
                    """
                    SELECT device_id, sensor_name, is_active, last_severity, last_reading, updated_at
                    FROM alert_states
                    WHERE is_active = 1 AND device_id = ?
                    ORDER BY updated_at DESC;
                    """,
                    (device_id,),
                ).fetchall()
            else:
                rows = self._execute(
                    conn,
                    """
                    SELECT device_id, sensor_name, is_active, last_severity, last_reading, updated_at
                    FROM alert_states
                    WHERE is_active = 1
                    ORDER BY updated_at DESC;
                    """,
                ).fetchall()
            return [dict(r) for r in rows]

    def acknowledge_alert(self, alert_id: int) -> dict[str, Any] | None:
        """Mark an alert record as acknowledged."""
        ack_ts = to_utc_iso()
        with self.connect() as conn:
            conn.execute("BEGIN;")
            try:
                self._execute(
                    conn,
                    """
                    UPDATE alerts
                    SET acknowledged = 1, acknowledged_at = COALESCE(acknowledged_at, ?)
                    WHERE id = ?;
                    """,
                    (ack_ts, alert_id),
                )
                row = self._execute(
                    conn,
                    """
                    SELECT
                        id, timestamp, sensor_name, reading, threshold,
                        severity, message, device_id, event_type,
                        acknowledged, acknowledged_at
                    FROM alerts
                    WHERE id = ?;
                    """,
                    (alert_id,),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(row) if row else None
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def export_readings_csv(
        self,
        *,
        hours: float | None = None,
        device_id: str | None = None,
    ) -> str:
        """Export historical readings to a CSV string."""
        clauses: list[str] = []
        params: list[Any] = []

        if hours is not None:
            cutoff = to_utc_iso(utc_now() - timedelta(hours=hours))
            clauses.append("timestamp >= ?")
            params.append(cutoff)
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "id",
                "timestamp_utc",
                "device_id",
                "methane_raw_adc",
                "hydrogen_raw_adc",
                "temperature_c",
                "humidity_pct",
            ]
        )

        with self.connect() as conn:
            rows = self._execute(
                conn,
                f"""
                SELECT id, timestamp, device_id, methane, hydrogen, temperature, humidity
                FROM sensor_readings
                {where_sql}
                ORDER BY timestamp ASC, id ASC;
                """,
                params,
            ).fetchall()
            for r in rows:
                writer.writerow(
                    [
                        r["id"],
                        r["timestamp"],
                        _sanitize_csv_cell(r["device_id"]),
                        r["methane"],
                        r["hydrogen"],
                        r["temperature"] if r["temperature"] is not None else "",
                        r["humidity"] if r["humidity"] is not None else "",
                    ]
                )

        return output.getvalue()

    def backup_database(self, backup_dir: str | Path | None = None) -> Path:
        """Create a consistent online SQLite backup using sqlite3.Connection.backup()."""
        if self.backend_name != "sqlite":
            raise NotImplementedError(
                "Local SQLite backup is only applicable when using SQLite; "
                "use Supabase automated backups or pg_dump for PostgreSQL."
            )

        target_dir = Path(backup_dir) if backup_dir else DEFAULT_BACKUP_DIR
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = utc_now().strftime("%Y%m%d_%H%M%SZ")
        dest_path = target_dir / f"gas_monitor_backup_{stamp}.db"

        with self.connect() as src_conn:
            dest_conn = sqlite3.connect(str(dest_path))
            try:
                src_conn.backup(dest_conn)
            finally:
                dest_conn.close()

        return dest_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Gas Monitor database maintenance utility")
    parser.add_argument("--init", action="store_true", help="Initialize database and tables")
    parser.add_argument("--backup", action="store_true", help="Create an online SQLite backup")
    parser.add_argument("--backup-dir", type=str, default=None, help="Backup target directory")
    args = parser.parse_args()

    db = GasMonitorDatabase()
    if args.init:
        target = db.db_path if db.backend_name == "sqlite" else "PostgreSQL (DATABASE_URL)"
        print(f"Database ({db.backend_name}) initialized at: {target}")
    if args.backup:
        out_path = db.backup_database(args.backup_dir)
        print(f"Database backup created at: {out_path}")
    if not args.init and not args.backup:
        parser.print_help()


if __name__ == "__main__":
    main()
