from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

from services.event_retention import prune_technical_events


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE events(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT,
            created_at TEXT,
            ts TEXT
        )
        """
    )
    return conn


def test_technical_event_retention_expires_noise_but_keeps_business_events() -> None:
    conn = _conn()
    rows = [
        ("auto_audio_error", "2026-09-01T00:00:00+00:00", None),
        ("start", "2026-09-01T00:00:00+00:00", None),
        ("auto_audio_error", "2026-09-22T00:00:00+00:00", None),
    ]
    conn.executemany("INSERT INTO events(name,created_at,ts) VALUES(?,?,?)", rows)

    result = prune_technical_events(
        conn=conn,
        now=datetime(2026, 9, 23, tzinfo=timezone.utc),
        retention_days=7,
        batch_size=10,
        max_batches=10,
        max_rows_per_name=100,
    )

    assert result.expired_deleted == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE name='start'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM events WHERE name='auto_audio_error'").fetchone()[0] == 1


def test_technical_event_retention_hard_caps_same_day_storm() -> None:
    conn = _conn()
    conn.executemany(
        "INSERT INTO events(name,created_at) VALUES(?,?)",
        [("idempotency_skip", "2026-09-23T10:00:00+00:00") for _ in range(12)],
    )

    result = prune_technical_events(
        conn=conn,
        now=datetime(2026, 9, 23, tzinfo=timezone.utc),
        retention_days=7,
        batch_size=3,
        max_batches=10,
        max_rows_per_name=5,
    )

    assert result.capped_deleted == 7
    assert conn.execute("SELECT COUNT(*) FROM events WHERE name='idempotency_skip'").fetchone()[0] == 5
