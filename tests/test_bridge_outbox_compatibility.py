from bridge_outbox_compatibility_probe import exercise_bridge_outbox


def test_bridge_outbox_excludes_future_typed_rows(monkeypatch):
    monkeypatch.setenv("APP_ENV", "test")
    exercise_bridge_outbox()


def test_bridge_leaves_future_attribution_events_pending():
    from services.db import db
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    with db() as conn:
        conn.execute("CREATE TABLE growth_funding_requests (id INTEGER PRIMARY KEY, requested_by INTEGER)")
        conn.execute("INSERT INTO events(user_id,name,event,created_at,meta,growth_conversion_processed) VALUES(?,?,?,?,?,0)", (98123,"demo_ack","demo_ack","2026-01-02T00:00:00+00:00","{}"))
    result=run_event_conversion_bridge_once()
    assert result.error=="bridge_projection_deferred" and result.processed==0
    with db() as conn:
        assert conn.execute("SELECT growth_conversion_processed FROM events WHERE user_id=?",(98123,)).fetchone()[0]==0
        assert conn.execute("SELECT count(*) FROM growth_conversion_outbox WHERE user_id=?",(98123,)).fetchone()[0]==0
