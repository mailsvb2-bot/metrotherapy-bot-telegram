"""Synthetic rollback compatibility exercise. Never import or run on a live DB."""
from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from unittest.mock import patch

from core.time_utils import utc_now
from services.db import db, tx
from services.db.runtime import CONFIG
from services.messenger import delivery_outbox as outbox, delivery_pool as pool


def exercise_bridge_outbox() -> None:
    if os.getenv("APP_ENV") != "test":
        raise RuntimeError("bridge compatibility requires an isolated test database")
    if CONFIG.uses_postgres:
        with db() as conn:
            name = conn.execute("SELECT current_database()").fetchone()[0]
        if name != "metrotherapy_ci" or os.getenv("POSTGRES_CI_SMOKE") != "1":
            raise RuntimeError("bridge compatibility requires the disposable CI database")
    stale = (utc_now() - timedelta(days=400)).isoformat()
    prefix = "bridge-compat-"
    def insert(key: str, platform: str, user: int, state: str, *, origin: str | None = None) -> int:
        fields = "platform,external_user_id,canonical_user_id,event_key,action,replies_json,status,attempts,available_at,locked_at,lock_token,last_error,created_at,updated_at,sent_at"
        values = [platform, str(user), user, prefix + key, "test", '[{"kind":"text","text":"synthetic","meta":{}}]', state, 0, stale, stale if state == "sending" else None, "foreign-token" if state == "sending" else None, "", stale, stale, stale if state == "sent" else None]
        if origin is not None:
            fields += ",origin"
            values.append(origin)
        with db() as conn:
            with tx(conn):
                conn.execute(f"INSERT INTO messenger_delivery_outbox({fields}) VALUES({','.join('?' for _ in values)})", values)  # nosec B608 - test-only fixed columns and placeholders
                return int(conn.execute("SELECT id FROM messenger_delivery_outbox WHERE platform=? AND event_key=?", (platform, prefix + key)).fetchone()[0])
    pre = insert("pre", "vk", 918001, "pending")
    first = pool.claim_stream_head(platform="vk")
    assert first and first.id == pre
    outbox.mark_delivery_sent(first)
    if CONFIG.uses_postgres:
        with db() as conn:
            with tx(conn):
                assert outbox.inbound_origin_sql(conn, "SELECT 1 /*inbound*/") == "SELECT 1 "
                assert conn.execute("SELECT 1 FROM pg_locks WHERE relation='messenger_delivery_outbox'::regclass AND pid=pg_backend_pid() AND mode='AccessShareLock' AND granted").fetchone() is not None
    with db() as conn:
        with tx(conn):
            conn.execute("ALTER TABLE messenger_delivery_outbox ADD COLUMN origin TEXT NOT NULL DEFAULT 'inbound_reply' CHECK(origin IN ('inbound_reply','funding_warning'))")
    warning = insert("warning", "vk", 918002, "pending", origin="funding_warning")
    foreign = insert("foreign", "vk", 918002, "sending", origin="funding_warning")
    sent = insert("sent", "max", 918003, "sent", origin="funding_warning")
    dead = insert("dead", "max", 918003, "dead", origin="funding_warning")
    a = insert("a", "vk", 918002, "pending", origin="inbound_reply")
    b = insert("b", "vk", 918002, "pending", origin="inbound_reply")
    c = insert("c", "max", 918003, "pending", origin="inbound_reply")
    first = pool.claim_stream_head(platform="vk")
    assert first and first.id == a
    assert pool.claim_stream_head(platform="vk") is None
    outbox.mark_delivery_sent(first)
    second = pool.claim_stream_head(platform="vk")
    assert second and second.id == b
    outbox.mark_delivery_sent(second)
    legacy = outbox.claim_due_deliveries(limit=10)
    assert [item.id for item in legacy] == [c]
    outbox.mark_delivery_sent(legacy[0])
    fake = outbox.ClaimedDelivery(foreign, "vk", "918002", 918002, prefix+"foreign", "test", '[]', 0, "foreign-token")
    outbox.mark_delivery_sent(fake)
    outbox.release_delivery_lease(fake)
    outbox.reschedule_delivery(fake, "synthetic failure")
    try:
        outbox.checkpoint_reply_progress(fake, 1)
    except RuntimeError as exc:
        assert str(exc) == "messenger_delivery_lease_lost"
    else:
        raise AssertionError("foreign progress was accepted")
    with patch.object(outbox, "send_reply_bundle", side_effect=AssertionError("provider must never be called")):
        try:
            asyncio.run(outbox._deliver_one(fake))
        except RuntimeError as exc:
            assert str(exc) == "messenger_delivery_lease_lost"
        else:
            raise AssertionError("foreign lease was accepted")
    pool.cleanup_delivery_history(sent_retention_days=1, dead_retention_days=7)
    with db() as conn:
        rows = [conn.execute("SELECT status,lock_token,attempts FROM messenger_delivery_outbox WHERE id=?", (i,)).fetchone() for i in (warning, foreign, sent, dead)]
        assert [row["status"] for row in rows] == ["pending", "sending", "sent", "dead"]
        assert rows[1]["lock_token"] == "foreign-token" and rows[1]["attempts"] == 0
        assert conn.execute("SELECT next_reply_index FROM messenger_delivery_reply_progress WHERE outbox_id=?", (foreign,)).fetchone() is None
        if CONFIG.uses_postgres:
            conn.execute("DELETE FROM messenger_delivery_outbox WHERE event_key LIKE ?", (prefix + "%",))
            conn.commit()
    print("BRIDGE_OUTBOX_COMPATIBILITY_OK")
