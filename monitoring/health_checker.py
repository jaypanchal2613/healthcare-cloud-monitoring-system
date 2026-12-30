import requests
import psycopg2
import os
import time
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


APP_URL = "http://127.0.0.1:5000/health"
QUEUE_PATH = os.getenv("MONITORING_QUEUE_PATH",
                       "/monitoring-data/monitoring_queue.sqlite3")


def get_db_connection():
    return psycopg2.connect(
        host=os.getenv("DB_HOST", "healthcare-db"),
        database=os.getenv("DB_NAME"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        port=5432,
        connect_timeout=5,
        options="-c timezone=UTC -c statement_timeout=10000 -c lock_timeout=5000"
    )


def check_application():
    try:
        start_time = time.monotonic()

        response = requests.get(APP_URL, timeout=5)

        response_time = (time.monotonic() - start_time) * 1000

        return {
            "service": "Flask Application",
            "status": "UP" if response.status_code == 200 else "DOWN",
            "response_time_ms": round(response_time, 2)
        }

    except requests.RequestException:
        return {
            "service": "Flask Application",
            "status": "DOWN",
            "response_time_ms": None
        }


def check_database():
    try:
        connection = get_db_connection()
        connection.close()

        return {
            "service": "PostgreSQL Database",
            "status": "UP",
            "response_time_ms": None
        }

    except psycopg2.Error:
        return {
            "service": "PostgreSQL Database",
            "status": "DOWN",
            "response_time_ms": None
        }


def ensure_monitoring_schema(cursor):
    # Serialize schema setup if the application and checker start together.
    cursor.execute("SELECT pg_advisory_xact_lock(695701)")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS monitoring_logs (
            id SERIAL PRIMARY KEY,
            service_name VARCHAR(100) NOT NULL,
            status VARCHAR(10) NOT NULL,
            response_time_ms DECIMAL(10, 2),
            checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)

    # Additive migration: existing rows and their IDs remain unchanged.
    cursor.execute("""
        ALTER TABLE monitoring_logs
        ADD COLUMN IF NOT EXISTS event_id UUID
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS monitoring_logs_event_id_uidx
        ON monitoring_logs (event_id)
    """)


def open_queue():
    # Keep the SQLite file in a Docker volume, not the container filesystem.
    Path(QUEUE_PATH).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(QUEUE_PATH, timeout=30)
    try:
        connection.execute("PRAGMA synchronous = FULL")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS pending_checks (
                event_id TEXT PRIMARY KEY,
                service_name TEXT NOT NULL,
                status TEXT NOT NULL,
                response_time_ms REAL,
                checked_at TEXT NOT NULL
            )
        """)
        connection.commit()
        return connection
    except Exception:
        connection.close()
        raise


def pending_count():
    with closing(open_queue()) as queue:
        return queue.execute("SELECT COUNT(*) FROM pending_checks").fetchone()[0]


def save_monitoring_result(result):
    # Write to the durable queue FIRST, even when PostgreSQL is healthy.
    # If PostgreSQL fails, no observed check is lost.
    checked_at = result.get("checked_at") or datetime.now(
        timezone.utc
    ).replace(tzinfo=None).isoformat(timespec="microseconds")

    with closing(open_queue()) as queue, queue:
        queue.execute("""
            INSERT INTO pending_checks
            (event_id, service_name, status, response_time_ms, checked_at)
            VALUES (?, ?, ?, ?, ?)
        """, (
            str(uuid.uuid4()),
            result["service"],
            result["status"],
            result["response_time_ms"],
            checked_at
        ))


def sync_pending_results():
    # Snapshot pending items. Concurrent executions may read the same rows,
    # but PostgreSQL's unique event_id prevents double-counting.
    with closing(open_queue()) as queue:
        records = queue.execute("""
            SELECT event_id, service_name, status, response_time_ms, checked_at
            FROM pending_checks
            ORDER BY checked_at, event_id
        """).fetchall()

    if not records:
        return 0

    # All inserts commit together. Any exception leaves the SQLite queue intact.
    with closing(get_db_connection()) as connection, connection:
        with connection.cursor() as cursor:
            ensure_monitoring_schema(cursor)
            cursor.executemany("""
                INSERT INTO monitoring_logs
                    (event_id, service_name, status, response_time_ms, checked_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (event_id) DO NOTHING
            """, records)

    # Only remove entries AFTER the PostgreSQL commit succeeds.
    # If interrupted here, the next retry safely ignores duplicate event IDs.
    with closing(open_queue()) as queue, queue:
        queue.executemany(
            "DELETE FROM pending_checks WHERE event_id = ?",
            [(record[0],) for record in records]
        )

    return len(records)


if __name__ == "__main__":
    print("HEALTHCARE CLOUD MONITORING")
    print("---------------------------")

    # Store each check promptly with the original UTC observation time.
    for check in (check_application, check_database):
        result = check()
        result["checked_at"] = datetime.now(timezone.utc).replace(
            tzinfo=None
        ).isoformat(timespec="microseconds")
        print(result)
        try:
            save_monitoring_result(result)
            print("Monitoring result saved to persistent queue.")
        except (sqlite3.Error, OSError) as error:
            print("ERROR: Could not persist monitoring result:", error)
            raise

    try:
        synced = sync_pending_results()
        print(f"Synchronized {synced} queued record(s) with PostgreSQL.")
    except psycopg2.Error as error:
        print("PostgreSQL unavailable or synchronization failed:", error)
        print(f"Pending records retained: {pending_count()}")
        print("Will retry on the next monitoring execution.")
