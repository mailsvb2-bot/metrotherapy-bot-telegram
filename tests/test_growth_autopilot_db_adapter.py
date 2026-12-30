from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from services import growth_autopilot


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
        self.conn.close()
        return False


def _fake_db(path: Path):
    return _DbCtx(path)


def _setup(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, user_id INTEGER, meta TEXT, created_at TEXT);
        CREATE TABLE demo_events(user_id INTEGER, sent_at_utc TEXT, ack_at_utc TEXT);
        CREATE TABLE users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT);
        CREATE TABLE payments(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            amount INTEGER,
            currency TEXT,
            created_at TEXT,
            provider_status TEXT,
            processing_status TEXT DEFAULT 'grant_pending',
            side_effects_done_at_utc TEXT,
            problem TEXT
        );
        CREATE TABLE subscriptions(user_id INTEGER, status TEXT, scope TEXT, plan_type TEXT);
        CREATE TABLE admin_ad_links(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT,
            campaign TEXT,
            creative TEXT,
            ad_spend TEXT,
            start_payload TEXT,
            url TEXT,
            created_at TEXT
        );
        """
    )


def _patch_snapshot_dependencies(monkeypatch, path: Path) -> None:
    monkeypatch.setattr(growth_autopilot, "db", lambda: _fake_db(path))
    monkeypatch.setattr(growth_autopilot, "_period_start", lambda period, **kwargs: "2026-05-10T00:00:00+00:00")
    monkeypatch.setattr(growth_autopilot, "_safe_segments", lambda: {})
    monkeypatch.setattr(growth_autopilot, "_safe_funnel2", lambda: {})


def _attr_meta(source="telegram_ads", campaign="may", creative="reels1") -> str:
    return json.dumps({"source": source, "campaign": campaign, "creative": creative})


def test_snapshot_counts_distinct_paid_users_separately_from_payment_rows(tmp_path, monkeypatch):
    path = tmp_path / "growth_autopilot.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute("INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)", (101, "buyer", "Анна"))
        conn.execute("INSERT INTO subscriptions(user_id, status, scope, plan_type) VALUES(?,?,?,?)", (101, "active", "morning", "5"))
        conn.execute(
            "INSERT INTO payments(user_id, amount, currency, created_at, provider_status) VALUES(?,?,?,?,?)",
            (101, 350000, "RUB", "2026-05-10T10:00:00+00:00", "succeeded"),
        )
        conn.execute(
            "INSERT INTO payments(user_id, amount, currency, created_at, provider_status) VALUES(?,?,?,?,?)",
            (101, 790000, "RUB", "2026-05-10T11:00:00+00:00", "succeeded"),
        )

    _patch_snapshot_dependencies(monkeypatch, path)

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")

    assert snapshot["payments"]["payments"] == 2
    assert snapshot["payments"]["paid_users"] == 1
    assert snapshot["funnel"]["paid_users"] == 1


def test_snapshot_counts_redirect_clicks_as_total_events(tmp_path, monkeypatch):
    path = tmp_path / "growth_autopilot_clicks.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute(
            "INSERT INTO events(name, user_id, meta, created_at) VALUES(?,?,?,?)",
            ("ad_click_redirect", 0, "{}", "2026-05-10T10:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO events(name, user_id, meta, created_at) VALUES(?,?,?,?)",
            ("ad_click_redirect", 0, "{}", "2026-05-10T10:01:00+00:00"),
        )
        conn.execute(
            "INSERT INTO events(name, user_id, meta, created_at) VALUES(?,?,?,?)",
            ("funnel_start_command", 101, "{}", "2026-05-10T10:02:00+00:00"),
        )

    _patch_snapshot_dependencies(monkeypatch, path)

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")

    assert snapshot["funnel"]["ad_clicks"] == 2
    assert snapshot["funnel"]["start_users"] == 1
    assert snapshot["funnel"]["click_to_start_pct"] is None
    assert snapshot["verified_acquisition"]["complete"] is False


def test_snapshot_builds_creative_diagnostics_from_attributed_events(tmp_path, monkeypatch):
    path = tmp_path / "growth_autopilot_creatives.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute(
            "INSERT INTO admin_ad_links(source, campaign, creative, ad_spend, start_payload, url, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                "telegram_ads",
                "may",
                "reels1",
                "340rub",
                "src_telegram_ads__camp_may__creative_reels1",
                "https://t.me/bot?start=p1",
                "2026-05-10T10:00:00+00:00",
            ),
        )
        for event_name in ["ad_click_redirect", "ad_click_redirect", "funnel_start_command", "demo_ack", "payment_success"]:
            conn.execute(
                "INSERT INTO events(name, user_id, meta, created_at) VALUES(?,?,?,?)",
                (event_name, 101, _attr_meta(), "2026-05-10T10:10:00+00:00"),
            )

    _patch_snapshot_dependencies(monkeypatch, path)

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")

    creative = snapshot["creative_diagnostics"]["items"][0]
    assert creative["source"] == "telegram_ads"
    assert creative["campaign"] == "may"
    assert creative["creative"] == "reels1"
    assert creative["clicks"] == 2
    assert creative["starts"] == 1
    assert creative["demo_ack"] == 1
    assert creative["payments"] == 1
    assert creative["click_to_start_pct"] == 50.0


def test_snapshot_keeps_ad_link_evidence_inside_selected_period(tmp_path, monkeypatch):
    path = tmp_path / "growth_autopilot_links.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute(
            "INSERT INTO admin_ad_links(source, campaign, creative, ad_spend, start_payload, url, created_at) VALUES(?,?,?,?,?,?,?)",
            ("telegram_ads", "current", "creative_a", "340rub", "p1", "https://t.me/bot?start=p1", "2026-05-10T10:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO admin_ad_links(source, campaign, creative, ad_spend, start_payload, url, created_at) VALUES(?,?,?,?,?,?,?)",
            ("partner", "old", "creative_b", "999rub", "p2", "https://t.me/bot?start=p2", "2026-05-01T10:00:00+00:00"),
        )

    _patch_snapshot_dependencies(monkeypatch, path)

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")

    assert snapshot["ad_links"]["links"] == 1
    assert snapshot["ad_links"]["spend_minor_low_confidence"] == 34000
    assert snapshot["ad_links"]["latest"][0]["campaign"] == "current"


def test_snapshot_keeps_access_alerts_inside_selected_period(tmp_path, monkeypatch):
    path = tmp_path / "growth_autopilot_alerts.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute("INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)", (201, "old", "Олег"))
        conn.execute("INSERT INTO users(user_id, username, first_name) VALUES(?,?,?)", (202, "new", "Ирина"))
        conn.execute(
            "INSERT INTO payments(user_id, amount, currency, created_at, provider_status) VALUES(?,?,?,?,?)",
            (201, 350000, "RUB", "2026-05-01T11:00:00+00:00", "succeeded"),
        )
        conn.execute(
            "INSERT INTO payments(user_id, amount, currency, created_at, provider_status) VALUES(?,?,?,?,?)",
            (202, 790000, "RUB", "2026-05-10T11:00:00+00:00", "succeeded"),
        )

    _patch_snapshot_dependencies(monkeypatch, path)

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")

    assert snapshot["access_alerts"]["count"] == 1
    assert snapshot["access_alerts"]["rows"][0]["user_id"] == 202


def test_growth_money_and_fulfillment_use_confirmed_provider_facts(tmp_path, monkeypatch):
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN
    from services.growth_autopilot_core import format_growth_autopilot_report

    path = tmp_path / "growth_money.db"
    stamp = "2026-05-10T12:00:00+00:00"
    with _fake_db(path) as conn:
        _setup(conn)
        rows = [
            (101, 100000, "RUB", "succeeded", "side_effects_done", stamp, ""),
            (102, 1200, "XTR", "succeeded", "side_effects_done", stamp, ""),  # gift or consumed practice
            (103, 200000, "RUB", "succeeded", "grant_pending", None, ""),
            (104, 999999, "RUB", None, "received", None, ""),
            (105, 888888, "RUB", "succeeded", "refund_partial_recorded", stamp, "partial_refund"),
            (106, 777777, "RUB", "refunded", "refunded", stamp, ""),
            (107, 666666, None, "succeeded", "side_effects_done", stamp, ""),
            (108, 555555, "RUB", "pending", "provider_waiting", None, ""),
            (SYNTHETIC_USER_ID_MIN, 444444, "RUB", "succeeded", "side_effects_done", stamp, ""),
        ]
        for uid, amount, currency, status, processing, done, problem in rows:
            conn.execute("INSERT INTO payments(user_id,amount,currency,created_at,provider_status,processing_status,side_effects_done_at_utc,problem) VALUES(?,?,?,?,?,?,?,?)",
                         (uid, amount, currency, stamp, status, processing, done, problem))
        conn.execute("INSERT INTO subscriptions VALUES(103,'active','morning','5')")
        conn.execute("INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at) VALUES('vk','test','a','100rub','p','https://example.test',?)", (stamp,))
        conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES('funnel_start_command',101,'{}',?)", (stamp,))
    _patch_snapshot_dependencies(monkeypatch, path)
    result = growth_autopilot.build_growth_autopilot_snapshot("today")
    money = result["payments"]
    assert money["payments"] == 3 and money["paid_users"] == 3 and money["rub_paid_users"] == 2
    assert money["revenue_minor"] == 300000 and money["stars_units"] == 1200
    assert money["unverified_count"] == 2 and money["refund_review_count"] == 1
    assert result["access_alerts"]["count"] == 1
    assert [row["user_id"] for row in result["access_alerts"]["rows"]] == [103]
    assert "scale_candidate" not in {rec["kind"] for rec in result["recommendations"]}
    assert "payment_access_guard" in {rec["kind"] for rec in result["recommendations"]}
    report = format_growth_autopilot_report(result)
    assert "3000 ₽" in report and "1200 XTR" in report and "требуют финансовой сверки: 3" in report


def test_growth_payment_review_count_is_not_capped_by_sample(tmp_path, monkeypatch):
    path = tmp_path / "review.db"
    with _fake_db(path) as conn:
        _setup(conn)
        for uid in range(1, 26):
            conn.execute("INSERT INTO payments(user_id,amount,currency,created_at,provider_status) VALUES(?,1000,'RUB','2026-05-10T12:00:00+00:00','succeeded')", (uid,))
    _patch_snapshot_dependencies(monkeypatch, path)
    result = growth_autopilot.build_growth_autopilot_snapshot("today")
    assert result["access_alerts"]["count"] == 25
    assert len(result["access_alerts"]["rows"]) == 5


def test_missing_financial_schema_means_unknown_not_zero_money(tmp_path, monkeypatch):
    path = tmp_path / "unknown.db"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute("DROP TABLE payments")
    _patch_snapshot_dependencies(monkeypatch, path)
    result = growth_autopilot.build_growth_autopilot_snapshot("today")
    assert result["payments"]["evidence_available"] is False
    assert result["access_alerts"]["available"] is False
    assert "данные недоступны" in growth_autopilot.format_growth_autopilot_report(result)


def test_payment_evidence_missing_aggregate_is_unavailable_not_zero(monkeypatch, tmp_path):
    import pytest
    from services import admin_growth_ops

    class EmptyResult:
        def execute(self, *_):
            return self

        def fetchall(self):
            return []

    with pytest.raises(sqlite3.DatabaseError, match="no aggregate"):
        admin_growth_ops.read_payment_evidence_in_conn(EmptyResult(), start=None)

    path = tmp_path / "report_empty.db"
    with _fake_db(path) as conn:
        _setup(conn)
    _patch_snapshot_dependencies(monkeypatch, path)
    monkeypatch.setattr(admin_growth_ops, "db", lambda: _fake_db(path))

    def no_aggregate(*args, **kwargs):
        raise sqlite3.DatabaseError("payment evidence query returned no aggregate")

    monkeypatch.setattr(admin_growth_ops, "read_payment_evidence_in_conn", no_aggregate)
    money, alerts = growth_autopilot._payment_evidence("today")
    assert money["evidence_available"] is False and alerts == []
    assert admin_growth_ops.access_alerts() is None

    def unexpected_error(*args, **kwargs):
        raise TypeError("broken payment contract")

    monkeypatch.setattr(admin_growth_ops, "read_payment_evidence_in_conn", unexpected_error)
    with pytest.raises(TypeError, match="broken payment contract"):
        growth_autopilot._payment_evidence("today")
    with pytest.raises(TypeError, match="broken payment contract"):
        admin_growth_ops.access_alerts()


def test_growth_cycle_persists_bounded_aggregate_checkpoint_and_restarts(tmp_path, monkeypatch):
    from datetime import datetime, timezone, timedelta
    from concurrent.futures import ThreadPoolExecutor
    from services import growth_apply_gateway

    path = tmp_path / "commercial-cycle.db"
    with _fake_db(path) as conn:
        conn.execute("CREATE TABLE engine_state(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER)")
    monkeypatch.setattr(growth_autopilot, "db", lambda: _fake_db(path))
    calls = []
    def collect(period):
        calls.append(period)
        return {"payments": {"evidence_available": True, "refund_review_count": 1},
                "verified_acquisition": {"complete": False, "choices": 10, "starts": 6, "paid": 2},
                "access_alerts": {"count": 1}, "data_quality": {"confidence": "low"},
                "recommendations": [{"kind": "payment_access_guard", "evidence": ["user private details"]}]}
    monkeypatch.setattr(growth_autopilot, "build_growth_autopilot_snapshot", collect)
    monkeypatch.setattr(growth_apply_gateway, "apply_gateway_snapshot", lambda **kw: {
        "ok": True, "counts": {"approved": 1}, "execution_counts": {"unknown": 1}, "latest": [{"execution_status": "unknown", "target_ref": "private campaign"}]})
    now = datetime(2026, 12, 25, 10, 15, tzinfo=timezone.utc)
    a = growth_autopilot.run_growth_cycle(now_utc=now)
    assert a["mode"] == "observe" and a["dispatch_allowed"] is False
    assert a["verified_choices"] is None and a["verified_paid"] is None
    assert "previous_action_requires_reconciliation" in a["blockers"]
    assert a["gateway_review_counts"] == {"approved": 1}
    assert a["latest_execution_counts"] == {"unknown": 1}
    assert growth_autopilot.run_growth_cycle(now_utc=now + timedelta(minutes=10)) == a
    assert calls == ["week"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: growth_autopilot.run_growth_cycle(now_utc=now + timedelta(hours=1)), range(2)))
    assert results[0] == results[1]
    assert results[0]["previous_cycle_hour_utc"] == a["hour_utc"]
    assert growth_autopilot.run_growth_cycle(now_utc=now) == results[0]
    with _fake_db(path) as conn:
        value, count = conn.execute("SELECT value, COUNT(*) FROM engine_state").fetchone()
        assert count == 1 and "user private details" not in value and "private campaign" not in value
    text = growth_autopilot.build_growth_cycle_report()
    assert "Режим: наблюдение" in text and "предыдущая операция требует сверки" in text
    assert "user private details" not in text


def test_missing_event_or_link_source_is_not_zero_and_does_not_issue_false_diagnoses(tmp_path, monkeypatch):
    path = tmp_path / "missing-event.db"
    with _fake_db(path) as conn:
        _setup(conn)
        for uid in range(1, 21):
            conn.execute("INSERT INTO demo_events VALUES(?, '2026-05-10T12:00:00+00:00', '2026-05-10T12:01:00+00:00')", (uid,))
        conn.execute("DROP TABLE events")
        conn.execute("DROP TABLE admin_ad_links")
    _patch_snapshot_dependencies(monkeypatch, path)
    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")
    assert snapshot["funnel"]["start_users"] is None
    assert snapshot["funnel"]["demo_ack_users"] is None
    assert snapshot["funnel"]["evidence_available"] is False
    assert snapshot["ad_links"]["evidence_available"] is False
    assert snapshot["creative_diagnostics"]["evidence_available"] is False
    assert snapshot["data_quality"]["confidence"] == "low"
    assert not {r["kind"] for r in snapshot["recommendations"]} & {
        "data_quality", "start_to_demo_drop", "creative_offer_mismatch", "tariff_to_checkout_drop", "checkout_to_payment_drop"
    }
    report = growth_autopilot._render_autopilot_snapshot(snapshot)
    assert "/start: недоступно" in report and "реестр рекламных ссылок: недоступен" in report
    assert "часть источников недоступна" in report


def test_activity_counters_exclude_synthetic_probes_and_label_bounded_link_sample(tmp_path, monkeypatch):
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN
    path = tmp_path / "bounded-event.db"
    stamp = "2026-05-10T12:00:00+00:00"
    with _fake_db(path) as conn:
        _setup(conn)
        for uid in (12, SYNTHETIC_USER_ID_MIN):
            conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES(?,?,?,?)", ("funnel_start_command", uid, _attr_meta(), stamp))
            conn.execute("INSERT INTO demo_events VALUES(?,?,?)", (uid, stamp, stamp))
        conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES(?,?,?,?)", ("ad_click_redirect", 0, _attr_meta(), stamp))
        for idx in range(51):
            conn.execute("INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at) VALUES('vk','test','a','100rub',?,'https://example.test',?)", (f"p{idx}", stamp))
    _patch_snapshot_dependencies(monkeypatch, path)
    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")
    assert snapshot["funnel"]["evidence_available"] is True
    assert snapshot["funnel"]["start_users"] == 1 and snapshot["funnel"]["demo_ack_users"] == 1
    assert snapshot["funnel"]["ad_clicks"] == 1
    assert snapshot["ad_links"]["links"] == 50 and snapshot["ad_links"]["complete"] is False
    assert snapshot["creative_diagnostics"]["complete"] is False
    assert "частичная выборка" in growth_autopilot._render_autopilot_snapshot(snapshot)
    assert "data_quality" not in {r["kind"] for r in snapshot["recommendations"]}


def test_period_reference_does_not_move_at_midnight_and_ack_is_own_activity(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    path = tmp_path / "period-reference.db"
    previous = "2026-05-09T23:59:00+00:00"
    today = "2026-05-10T12:00:00+00:00"
    with _fake_db(path) as conn:
        _setup(conn)
        conn.execute("INSERT INTO events(name,user_id,meta,created_at) VALUES(?,?,?,?)", ("funnel_start_command", 21, "{}", today))
        conn.execute("INSERT INTO demo_events VALUES(?,?,?)", (21, today, today))
        conn.execute("INSERT INTO demo_events VALUES(?,?,?)", (22, previous, today))
        conn.execute("INSERT INTO demo_events VALUES(?,?,?)", (23, previous, previous))
        conn.execute("INSERT INTO payments(user_id,amount,currency,created_at,provider_status) VALUES(?,?,?,?,?)",
                     (21, 100, "RUB", today, "succeeded"))
        conn.execute("INSERT INTO admin_ad_links(source,campaign,creative,ad_spend,start_payload,url,created_at) VALUES(?,?,?,?,?,?,?)",
                     ("vk", "fixture", "a", "1rub", "fixture", "https://example.test", today))

    real_period_start = growth_autopilot._period_start
    _patch_snapshot_dependencies(monkeypatch, path)
    monkeypatch.setattr(growth_autopilot, "_period_start", real_period_start)
    midnight = datetime(2026, 5, 10, 23, 59, 59, tzinfo=timezone.utc)
    next_day = datetime(2026, 5, 11, 0, 0, 1, tzinfo=timezone.utc)
    times = iter((midnight, next_day))
    monkeypatch.setattr(growth_autopilot, "_utc_now", lambda: next(times, next_day))

    snapshot = growth_autopilot.build_growth_autopilot_snapshot("today")
    assert snapshot["period_start_utc"] == "2026-05-10T00:00:00+00:00"
    assert snapshot["period_reference_utc"] == midnight.isoformat()
    assert snapshot["generated_at_utc"] == next_day.isoformat()
    assert snapshot["verified_acquisition"]["observed_through_utc"] == midnight.isoformat()
    assert snapshot["funnel"]["start_users"] == 1
    assert snapshot["funnel"]["demo_sent_users"] == 1
    assert snapshot["funnel"]["demo_ack_users"] == 2
    assert snapshot["payments"]["paid_users"] == 1
    assert snapshot["ad_links"]["links"] == 1
    assert snapshot["period_read_basis"] == "independent_current_state_reads"
    text = growth_autopilot._render_autopilot_snapshot(snapshot)
    assert "2026-05-10T00:00:00+00:00" in text
    assert "не атомарный снимок" in text
