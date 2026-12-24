from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from services import growth_conversion_event_bridge as bridge
from services import growth_conversion_hub
from services.growth_conversion_event_bridge_core import map_event_to_conversion
from services.migrations.growth_conversion_bridge_state_v2 import apply as apply_bridge_state_v2
from services.migrations.growth_conversion_bridge_event_marker_v3 import apply as apply_event_marker
from services.migrations.growth_conversion_outbox_v1 import apply as apply_outbox_v1
from services.migrations.growth_measurement_cohort_v1 import apply as apply_measurement_cohort
from services.migrations.growth_measurement_ticket_v1 import apply as apply_measurement_ticket


class _DbCtx:
    def __init__(self, path: Path):
        self.path = path
        self.conn: sqlite3.Connection | None = None

    def __enter__(self):
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        assert self.conn is not None
        if exc_type is None:
            self.conn.commit()
        else:
            self.conn.rollback()
        self.conn.close()
        return False


def _fake_db(path: Path):
    return _DbCtx(path)


def _prepare(path: Path) -> None:
    with _fake_db(path) as conn:
        conn.execute(
            """
            CREATE TABLE events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                event TEXT,
                ts TEXT,
                name TEXT,
                meta TEXT,
                created_at TEXT
            )
            """
        )
        apply_outbox_v1(conn)
        apply_bridge_state_v2(conn)
        apply_event_marker(conn)
        apply_measurement_ticket(conn)
        apply_measurement_cohort(conn)


def _insert_event(conn, *, user_id: int, name: str = "", event: str = "", meta=None) -> int:
    cursor = conn.execute(
        "INSERT INTO events(user_id, name, event, meta, created_at) VALUES(?,?,?,?,?)",
        (int(user_id), name, event, json.dumps(meta or {}), "2026-07-10T10:00:00+00:00"),
    )
    return int(cursor.lastrowid)


def test_event_bridge_core_maps_only_canonical_downstream_events():
    mapped = map_event_to_conversion(
        {"id": 7, "user_id": 42, "name": "demo_ack", "meta": '{"kind":"work"}'},
        attribution={"source": "telegram_ads", "campaign": "may", "payload": "private-link"},
    )

    assert mapped is not None
    assert mapped["conversion_type"] == "demo_ack"
    assert mapped["external_event_id"] == "events:7"
    assert mapped["attribution"]["source"] == "telegram_ads"
    assert mapped["payload"] == {"event_id": 7, "event_created_at": ""}
    assert mapped["attribution"] == {"source": "telegram_ads", "campaign": "may"}
    assert mapped["target_provider"] == "none"
    assert map_event_to_conversion({"id": 8, "user_id": 42, "name": "demo_sent"}) is None


def test_bridge_uses_attribution_preceding_each_event_and_advances_cursor(tmp_path, monkeypatch):
    path = tmp_path / "event_bridge.db"
    _prepare(path)
    monkeypatch.setattr(bridge, "db", lambda: _fake_db(path))

    with _fake_db(path) as conn:
        _insert_event(
            conn,
            user_id=42,
            name="funnel_start_command",
            meta={"source": "telegram_ads", "campaign": "old", "creative": "reels1",
                  "payload": "original-start", "yclid": "not-a-verified-click"},
        )
        demo_event_id = _insert_event(conn, user_id=42, name="demo_ack", meta={"kind": "work", "private_note": "local-note"})
        _insert_event(
            conn,
            user_id=42,
            name="funnel_start_command",
            meta={"source": "partner", "campaign": "new", "creative": "post1"},
        )
        tariff_event_id = _insert_event(conn, user_id=42, event="sub_menu_open", meta={"scope": "morning"})

    result = bridge.run_event_conversion_bridge_once(batch_size=100)

    assert result.processed == 2
    assert result.inserted == 2
    assert result.duplicates == 0
    assert result.last_event_id == tariff_event_id

    with _fake_db(path) as conn:
        rows = conn.execute(
            "SELECT external_event_id, conversion_type, attribution_json, payload_json, target_provider, dispatch_allowed "
            "FROM growth_conversion_outbox ORDER BY id"
        ).fetchall()
        original = conn.execute("SELECT meta FROM events WHERE id=?", (demo_event_id,)).fetchone()
        assert json.loads(original["meta"])["private_note"] == "local-note"
        state = conn.execute(
            "SELECT last_event_id, last_batch_size, last_inserted FROM growth_conversion_bridge_state"
        ).fetchone()

    assert rows[0]["external_event_id"] == f"events:{demo_event_id}"
    assert rows[0]["conversion_type"] == "demo_ack"
    assert json.loads(rows[0]["attribution_json"]) == {
        "source": "telegram_ads", "campaign": "old", "creative": "reels1",
    }
    assert json.loads(rows[0]["payload_json"]) == {
        "event_id": demo_event_id, "event_created_at": "2026-07-10T10:00:00+00:00",
    }
    assert all(row["target_provider"] == "none" for row in rows)
    assert rows[1]["external_event_id"] == f"events:{tariff_event_id}"
    assert rows[1]["conversion_type"] == "tariff_open"
    assert json.loads(rows[1]["attribution_json"])["campaign"] == "new"
    assert all(row["dispatch_allowed"] == 0 for row in rows)
    assert state["last_event_id"] == tariff_event_id
    assert state["last_batch_size"] == 2
    assert state["last_inserted"] == 2

    second = bridge.run_event_conversion_bridge_once(batch_size=100)
    assert second.processed == 0
    assert second.inserted == 0
    assert second.last_event_id == tariff_event_id


def test_bridge_batch_rolls_back_outbox_and_cursor_together(tmp_path, monkeypatch):
    path = tmp_path / "event_bridge_rollback.db"
    _prepare(path)
    monkeypatch.setattr(bridge, "db", lambda: _fake_db(path))

    with _fake_db(path) as conn:
        _insert_event(conn, user_id=7, name="funnel_start_command", meta={"source": "telegram_ads"})
        _insert_event(conn, user_id=7, name="demo_ack")
        _insert_event(conn, user_id=7, name="sub_menu_open")

    original = growth_conversion_hub.enqueue_conversion_dry_run_tx
    calls = 0

    def _fail_second(conn, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("synthetic_bridge_failure")
        return original(conn, **kwargs)

    monkeypatch.setattr(bridge, "enqueue_conversion_dry_run_tx", _fail_second)

    with pytest.raises(RuntimeError, match="synthetic_bridge_failure"):
        bridge.run_event_conversion_bridge_once(batch_size=100)

    with _fake_db(path) as conn:
        outbox_count = conn.execute("SELECT COUNT(*) AS n FROM growth_conversion_outbox").fetchone()["n"]
        state_count = conn.execute("SELECT COUNT(*) AS n FROM growth_conversion_bridge_state").fetchone()["n"]
        assert conn.execute("SELECT SUM(growth_conversion_processed) FROM events").fetchone()[0] == 0

    assert outbox_count == 0
    assert state_count == 0


def test_bridge_safe_degrades_when_schema_is_missing(tmp_path, monkeypatch):
    path = tmp_path / "missing_bridge_schema.db"
    monkeypatch.setattr(bridge, "db", lambda: _fake_db(path))

    result = bridge.run_event_conversion_bridge_safe()

    assert result.processed == 0
    assert "schema_not_migrated" in result.error


@pytest.mark.parametrize("start_meta", [None, "{not-json"])
def test_unavailable_start_attribution_does_not_block_local_count_or_enable_delivery(tmp_path, monkeypatch, start_meta):
    path = tmp_path / "bridge_bad_attribution.db"
    _prepare(path)
    monkeypatch.setattr(bridge, "db", lambda: _fake_db(path))
    with _fake_db(path) as conn:
        if start_meta is not None:
            start = _insert_event(conn, user_id=42, name="funnel_start_command")
            conn.execute("UPDATE events SET meta=? WHERE id=?", (start_meta, start))
        event_id = _insert_event(conn, user_id=42, name="demo_ack")
    result = bridge.run_event_conversion_bridge_once()
    assert result.inserted == 1 and result.last_event_id == event_id
    with _fake_db(path) as conn:
        row = conn.execute(
            "SELECT attribution_json, target_provider, dispatch_allowed FROM growth_conversion_outbox"
        ).fetchone()
    assert json.loads(row["attribution_json"]) == {}
    assert row["target_provider"] == "none" and row["dispatch_allowed"] == 0



def test_v2_bridge_backfills_native_demo_and_tariffs_once_without_paid_audio(tmp_path, monkeypatch):
    path = tmp_path / "native_bridge.db"
    _prepare(path)
    monkeypatch.setattr(bridge, "db", lambda: _fake_db(path))
    monkeypatch.setattr(growth_conversion_hub, "db", lambda: _fake_db(path))
    with _fake_db(path) as conn:
        conn.execute("ALTER TABLE events ADD COLUMN source TEXT")
        _insert_event(conn, user_id=42, name="funnel_start_command", meta={"source":"vk_post","campaign":"spring", "creative":"short", "payload":"private"})
        legacy_id = _insert_event(conn, user_id=42, name="demo_ack")
        growth_conversion_hub.enqueue_conversion_dry_run_tx(conn, conversion_type="demo_ack", source_platform="telegram",
            source_event="demo_ack", external_event_id=f"events:{legacy_id}", user_id=42)
        valid_id = _insert_event(conn, user_id=42, name="audio_listened", meta={"sequence_key":"demo","source":"manual_confirmed","title":"private"})
        invalid_id = _insert_event(conn, user_id=42, name="audio_listened", meta={"sequence_key":"full","source":"manual_confirmed"})
        tariff_id = _insert_event(conn, user_id=42, name="sub_menu_open", meta={"surface":"package_checkout"})
        conn.execute("UPDATE events SET source='vk' WHERE id IN (?,?)",(valid_id,invalid_id))
        conn.execute("UPDATE events SET source='max' WHERE id=?",(tariff_id,))
        conn.execute("INSERT INTO growth_conversion_bridge_state(bridge_name,last_event_id) VALUES('events_to_growth_conversions_v1',?)",(tariff_id,))
    result = bridge.run_event_conversion_bridge_once()
    assert result.inserted == 2 and result.duplicates == 1 and result.last_event_id == tariff_id
    later = bridge.run_event_conversion_bridge_once()
    assert later.processed == 0
    with _fake_db(path) as conn:
        rows = [dict(row) for row in conn.execute("SELECT source_platform, conversion_type, external_event_id, attribution_json, payload_json, created_at, dispatch_allowed FROM growth_conversion_outbox ORDER BY id")]
    assert [(r["source_platform"],r["conversion_type"]) for r in rows] == [("telegram","demo_ack"),("vk","demo_ack"),("max","tariff_open")]
    assert rows[1]["created_at"] == "2026-07-10T10:00:00+00:00"
    assert all(r["dispatch_allowed"] == 0 for r in rows)
    assert json.loads(rows[1]["attribution_json"]) == {"source":"vk_post","campaign":"spring","creative":"short"}
    assert "private" not in rows[1]["payload_json"] and "private" not in rows[1]["attribution_json"]
    report = growth_conversion_hub.build_conversion_hub_report("all")
    assert "VK: 1 / 0" in report and "MAX: 0 / 1" in report
    assert growth_conversion_hub.conversion_hub_snapshot("today")["counts"].get("tariff_open",0) == 0



def test_bridge_does_not_invent_platform_date_or_demo_receipt(tmp_path, monkeypatch):
    path = tmp_path / "unknown_native_events.db"
    _prepare(path)
    monkeypatch.setattr(bridge,"db",lambda: _fake_db(path))
    monkeypatch.setattr(growth_conversion_hub,"db",lambda: _fake_db(path))
    assert map_event_to_conversion({"id":0,"name":"audio_listened"}) is None
    with _fake_db(path) as conn:
        conn.execute("ALTER TABLE events ADD COLUMN source TEXT")
        event_id = _insert_event(conn,user_id=42,name="audio_listened",meta={"sequence_key":"demo","source":"manual_confirmed"})
        _insert_event(conn,user_id=42,name="audio_listened",meta={"sequence_key":"demo","source":"sent"})
        bad_date = _insert_event(conn,user_id=42,name="sub_menu_open")
        conn.execute("UPDATE events SET source='runtime',created_at='not-a-date' WHERE id=?",(bad_date,))
        conn.execute("UPDATE events SET created_at='2026-07-10 10:00:00' WHERE id=?",(event_id,))
    result = bridge.run_event_conversion_bridge_once()
    assert result.processed == 3 and result.inserted == 2 and result.last_event_id == bad_date
    with _fake_db(path) as conn:
        rows=[dict(r) for r in conn.execute("SELECT source_platform,created_at,conversion_type FROM growth_conversion_outbox ORDER BY id")]
    assert rows == [
        {"source_platform":"unknown","created_at":"2026-07-10T10:00:00+00:00","conversion_type":"demo_ack"},
        {"source_platform":"unknown","created_at":"","conversion_type":"tariff_open"},
    ]
    assert growth_conversion_hub.conversion_hub_snapshot("today")["counts"] == {}
    assert growth_conversion_hub.conversion_hub_snapshot("all")["messenger_counts"] == {"unknown":{"demo_ack":1,"tariff_open":1}}
    assert bridge.run_event_conversion_bridge_once().processed == 0



def test_bridge_partial_migrations_report_precise_optional_blocker(tmp_path, monkeypatch):
    path = tmp_path / "partial_native_bridge.db"
    monkeypatch.setattr(bridge,"db",lambda: _fake_db(path))
    with _fake_db(path) as conn:
        conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY)")
    assert "growth_conversion_outbox_schema_not_migrated" in bridge.run_event_conversion_bridge_safe().error
    with _fake_db(path) as conn:
        apply_outbox_v1(conn)
    assert "growth_conversion_bridge_state_schema_not_migrated" in bridge.run_event_conversion_bridge_safe().error
    with _fake_db(path) as conn:
        apply_bridge_state_v2(conn)
    assert "growth_conversion_bridge_event_marker_schema_not_migrated" in bridge.run_event_conversion_bridge_safe().error
    with _fake_db(path) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM growth_conversion_outbox").fetchone()["n"] == 0


def test_marker_migration_replays_legacy_rows_even_below_cursor(tmp_path, monkeypatch):
    path = tmp_path / "legacy_marker.db"
    with _fake_db(path) as conn:
        conn.execute("CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT,user_id INTEGER,name TEXT,event TEXT,ts TEXT,meta TEXT,created_at TEXT)")
        apply_outbox_v1(conn)
        apply_bridge_state_v2(conn)
        apply_measurement_ticket(conn)
        apply_measurement_cohort(conn)
        first = _insert_event(conn, user_id=42, name="sub_menu_open")
        second = _insert_event(conn, user_id=43, name="demo_ack")
        ignored = _insert_event(conn, user_id=44, name="audio_listened", meta={"sequence_key":"full","source":"manual_confirmed"})
        legacy = growth_conversion_hub.enqueue_conversion_dry_run_tx(conn, conversion_type="tariff_open", source_platform="telegram",
                     source_event="sub_menu_open", external_event_id=f"events:{first}", user_id=42)
        conn.execute("INSERT INTO growth_conversion_bridge_state(bridge_name,last_event_id) VALUES(?,?)", (bridge.BRIDGE_NAME,1000))
        apply_event_marker(conn)
        apply_event_marker(conn)
        assert [x[0] for x in conn.execute("SELECT growth_conversion_processed FROM events ORDER BY id")] == [0,0,0]
    monkeypatch.setattr(bridge,"db",lambda: _fake_db(path))
    result = bridge.run_event_conversion_bridge_once(batch_size=500)
    assert (result.processed,result.inserted,result.duplicates,result.last_event_id) == (3,1,1,1000)
    assert bridge.run_event_conversion_bridge_once().processed == 0
    with _fake_db(path) as conn:
        assert [x[0] for x in conn.execute("SELECT growth_conversion_processed FROM events ORDER BY id")] == [1,1,1]
        rows = conn.execute("SELECT id,external_event_id FROM growth_conversion_outbox ORDER BY id").fetchall()
        assert len(rows) == 2 and tuple(rows[0]) == (legacy.row_id,f"events:{first}")
        assert rows[1]["external_event_id"] == f"events:{second}" and rows[1]["id"] > legacy.row_id
        assert not conn.execute("SELECT 1 FROM growth_conversion_outbox WHERE external_event_id=?",(f"events:{ignored}",)).fetchone()


def test_forged_duplicate_cannot_confirm_projection(tmp_path, monkeypatch):
    path = tmp_path / "wrong_account_duplicate.db"
    _prepare(path)
    monkeypatch.setattr(bridge,"db",lambda: _fake_db(path))
    with _fake_db(path) as conn:
        eid = _insert_event(conn, user_id=42,name="sub_menu_open")
        wrong = growth_conversion_hub.enqueue_conversion_dry_run_tx(conn,conversion_type="tariff_open",source_platform="telegram",
                         source_event="sub_menu_open",external_event_id=f"events:{eid}",user_id=43)
    result = bridge.run_event_conversion_bridge_safe()
    assert "conversion_projection_identity_conflict" in result.error
    with _fake_db(path) as conn:
        assert conn.execute("SELECT growth_conversion_processed FROM events WHERE id=?",(eid,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox").fetchone()[0] == 1
        conn.execute("DELETE FROM growth_conversion_outbox WHERE id=?",(wrong.row_id,))
    assert bridge.run_event_conversion_bridge_once().inserted == 1
