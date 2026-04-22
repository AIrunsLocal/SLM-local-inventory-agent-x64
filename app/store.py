from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any


def initialize_store(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS scans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_name TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                model_count INTEGER NOT NULL,
                preferred_backend TEXT,
                snapshot_path TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_name TEXT NOT NULL,
                scanned_at TEXT NOT NULL,
                model_name TEXT NOT NULL,
                runtime TEXT NOT NULL,
                format TEXT,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                path TEXT,
                last_modified TEXT
            );

            CREATE TABLE IF NOT EXISTS npu_access_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
                call_type TEXT NOT NULL DEFAULT 'inference',
                latency_ms REAL NOT NULL DEFAULT 0
            );
            """
        )


def persist_snapshot(db_path: Path, snapshot: dict[str, Any], snapshot_path: Path) -> None:
    initialize_store(db_path)
    models = snapshot.get("models", [])
    device_name = snapshot.get("device", {}).get("name", "unknown-device")
    scanned_at = snapshot.get("scan_time", "")
    preferred_backend = snapshot.get("acceleration", {}).get("preferred_backend", "cpu")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO scans (device_name, scanned_at, model_count, preferred_backend, snapshot_path)
            VALUES (?, ?, ?, ?, ?)
            """,
            (device_name, scanned_at, len(models), preferred_backend, str(snapshot_path)),
        )
        conn.executemany(
            """
            INSERT INTO model_observations
                (device_name, scanned_at, model_name, runtime, format, size_bytes, path, last_modified)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    device_name,
                    scanned_at,
                    model.get("name", "unknown-model"),
                    model.get("runtime", "unknown-runtime"),
                    model.get("format", "unknown"),
                    int(model.get("size_bytes", 0) or 0),
                    model.get("path"),
                    model.get("last_modified"),
                )
                for model in models
            ],
        )


def historical_metrics(db_path: Path, limit: int = 25) -> list[dict[str, Any]]:
    initialize_store(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT
                model_name,
                runtime,
                format,
                COUNT(*) AS observations,
                COUNT(DISTINCT device_name) AS device_count,
                MAX(size_bytes) AS largest_size_bytes,
                MIN(scanned_at) AS first_seen,
                MAX(scanned_at) AS last_seen
            FROM model_observations
            GROUP BY model_name, runtime, format
            ORDER BY observations DESC, largest_size_bytes DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
