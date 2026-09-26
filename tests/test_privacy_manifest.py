from __future__ import annotations

import sqlite3

import pytest

from services.db import db
from services.privacy_controls import erase_user_behavioral_data, export_user_data_snapshot
from services.privacy_manifest import MANIFEST_VERSION, validate_privacy_manifest


def test_current_schema_has_explicit_policy_for_every_user_owned_table() -> None:
    with db() as conn:
        report = validate_privacy_manifest(conn, strict=False)
    assert report.ok, {
        "unknown": report.unknown_tables,
        "invalid": report.invalid_policies,
        "missing_required": report.missing_required_tables,
    }
    assert "payments" in report.discovered_user_tables
    assert "mood_sessions" in report.discovered_user_tables
    assert "messenger_delivery_outbox" in report.discovered_user_tables
    assert "yookassa_refunds" in report.discovered_user_tables
    assert "sales_lead_notes" in report.discovered_user_tables
    assert "sales_lead_audit" in report.discovered_user_tables
    assert "sales_outbound_messages" in report.discovered_user_tables


def test_new_user_owned_table_fails_closed_until_policy_is_added() -> None:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE privacy_manifest_unknown_fixture(id INTEGER PRIMARY KEY, user_id INTEGER, payload TEXT)"
    )
    report = validate_privacy_manifest(conn, strict=False)
    assert "privacy_manifest_unknown_fixture" in report.unknown_tables
    with pytest.raises(RuntimeError, match="privacy_manifest_invalid"):
        validate_privacy_manifest(conn, strict=True)
    conn.close()


def test_export_and_erasure_record_manifest_version() -> None:
    user_id = 885001
    with db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO users(user_id,username,first_name,demo_uses) VALUES(?,?,?,?)",
            (user_id, "privacy_manifest_user", "Manifest", 1),
        )
        conn.execute(
            "INSERT INTO events(user_id,event,ts,meta) VALUES(?,?,?,?)",
            (user_id, "manifest_event", "2026-07-17T00:00:00+00:00", "{}"),
        )
        conn.commit()

    snapshot = export_user_data_snapshot(user_id)
    assert snapshot["privacy_manifest_version"] == MANIFEST_VERSION
    assert snapshot["tables"]["users"][0]["username"] == "privacy_manifest_user"

    result = erase_user_behavioral_data(user_id, reason="manifest_test")
    assert result.manifest_version == MANIFEST_VERSION
    assert result.deleted_tables["events"] == 1
    with db() as conn:
        user = conn.execute(
            "SELECT username,first_name,demo_uses FROM users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        audit = conn.execute(
            "SELECT retained_tables FROM privacy_erasure_log WHERE user_id=? ORDER BY id DESC LIMIT 1",
            (user_id,),
        ).fetchone()
    assert user["username"] is None
    assert user["first_name"] is None
    assert int(user["demo_uses"]) == 0
    assert MANIFEST_VERSION in str(audit["retained_tables"])


def test_sales_lead_children_are_exported_and_erased_via_relational_ownership() -> None:
    user_id = 885002
    now = "2026-09-26T00:00:00+00:00"
    with db() as conn:
        cursor = conn.execute(
            """
            INSERT INTO sales_leads(
                lead_key,user_id,display_name,source,stage,stage_source,
                revenue_minor,currency,version,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
            """.strip(),
            ("privacy-relational-885002", user_id, "Private Name", "organic", "new", "auto", 0, "RUB", 1, now, now),
        )
        lead_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO sales_lead_notes(lead_id,author_id,note_text,created_at) VALUES(?,?,?,?)",
            (lead_id, 1, "sensitive note", now),
        )
        conn.execute(
            """
            INSERT INTO sales_lead_audit(
                lead_id,event_type,actor_id,before_json,after_json,details_json,created_at
            ) VALUES(?,?,?,?,?,?,?)
            """.strip(),
            (lead_id, "created", 1, "{}", '{"name":"Private Name"}', '{"message":"private"}', now),
        )
        conn.execute(
            """
            INSERT INTO sales_outbound_messages(
                idempotency_key,lead_id,actor_id,platform,external_user_id,message_text,
                status,created_at,updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?)
            """.strip(),
            ("privacy-outbound-885002", lead_id, 1, "telegram", str(user_id), "private message", "prepared", now, now),
        )
        conn.commit()

    snapshot = export_user_data_snapshot(user_id)
    assert snapshot["tables"]["sales_lead_notes"][0]["note_text"] == "sensitive note"
    assert snapshot["tables"]["sales_lead_audit"][0]["lead_id"] == lead_id
    assert snapshot["tables"]["sales_outbound_messages"][0]["message_text"] == "private message"

    result = erase_user_behavioral_data(user_id, reason="relational_manifest_test")
    assert result.deleted_tables["sales_lead_notes"] == 1
    assert result.deleted_tables["sales_lead_audit"] == 1
    assert result.deleted_tables["sales_outbound_messages"] == 1
    with db() as conn:
        lead = conn.execute(
            "SELECT display_name,username,campaign,creative,closed_reason FROM sales_leads WHERE id=?",
            (lead_id,),
        ).fetchone()
        counts = {
            table: int(conn.execute(f"SELECT COUNT(*) AS n FROM {table} WHERE lead_id=?", (lead_id,)).fetchone()["n"])
            for table in ("sales_lead_notes", "sales_lead_audit", "sales_outbound_messages")
        }
    assert lead["display_name"] == "[deleted user]"
    assert lead["username"] is None
    assert all(value == 0 for value in counts.values())
