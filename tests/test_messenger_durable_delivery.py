import importlib
import json

import pytest


def _reload(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("METRO_DB_ENGINE", "sqlite")
    monkeypatch.setenv("METRO_DB_PATH", str(tmp_path / "durable-delivery.db"))
    monkeypatch.setenv("DATABASE_URL", "")

    module_names = [
        "core.paths",
        "services.db.runtime",
        "services.db.core",
        "services.migrations",
        "services.schema_core",
        "services.schema",
        "services.messenger.webhook_dedupe",
        "services.messenger.delivery_outbox",
    ]
    modules = {}
    for name in module_names:
        module = importlib.import_module(name)
        modules[name] = importlib.reload(module)
    modules["services.schema"].init_db()
    return (
        modules["services.messenger.webhook_dedupe"],
        modules["services.messenger.delivery_outbox"],
        modules["services.db.core"],
    )


def _enqueue(dedupe, outbox, *, platform, event_key, user_id, text):
    from services.messenger.text_ui import MessengerReply

    payload = {"type": "message_created", "message": {"id": event_key}}
    assert dedupe.claim_inbound_event(platform, event_key, payload) is True
    assert outbox.persist_reply_bundle(
        platform=platform,
        external_user_id=f"{platform}-{user_id}",
        canonical_user_id=user_id,
        event_key=event_key,
        replies=[MessengerReply(text=text)],
        action="continue",
    ) is True


def test_inbound_claim_can_retry_failed_event(monkeypatch, tmp_path):
    dedupe, _, _ = _reload(monkeypatch, tmp_path)
    payload = {"type": "message_new", "object": {"message": {"id": 1}}}

    assert dedupe.claim_inbound_event("vk", "event-1", payload) is True
    assert dedupe.claim_inbound_event("vk", "event-1", payload) is False

    dedupe.fail_inbound_event("vk", "event-1", payload, "synthetic failure")
    assert dedupe.claim_inbound_event("vk", "event-1", payload) is True


def test_persist_reply_bundle_completes_inbound_and_is_idempotent(monkeypatch, tmp_path):
    dedupe, outbox, db_core = _reload(monkeypatch, tmp_path)
    from services.messenger.text_ui import MessengerReply

    payload = {"type": "message_new", "object": {"message": {"id": 2}}}
    assert dedupe.claim_inbound_event("vk", "event-2", payload) is True

    inserted = outbox.persist_reply_bundle(
        platform="vk",
        external_user_id="vk-42",
        canonical_user_id=42,
        event_key="event-2",
        replies=[MessengerReply(text="hello", meta={"session_id": "7"})],
        action="menu",
    )
    assert inserted is True

    duplicate = outbox.persist_reply_bundle(
        platform="vk",
        external_user_id="vk-42",
        canonical_user_id=42,
        event_key="event-2",
        replies=[MessengerReply(text="hello")],
        action="menu",
    )
    assert duplicate is False

    with db_core.db() as conn:
        event = conn.execute(
            "SELECT status, completed_at FROM messenger_webhook_events WHERE platform=? AND event_key=?",
            ("vk", "event-2"),
        ).fetchone()
        rows = conn.execute(
            "SELECT replies_json, status FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",
            ("vk", "event-2"),
        ).fetchall()

    assert event["status"] == "completed"
    assert event["completed_at"]
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert json.loads(rows[0]["replies_json"])[0]["text"] == "hello"


def test_claim_and_mark_delivery_sent(monkeypatch, tmp_path):
    dedupe, outbox, _ = _reload(monkeypatch, tmp_path)
    _enqueue(dedupe, outbox, platform="max", event_key="max-event-1", user_id=42, text="ready")

    claimed = outbox.claim_due_deliveries(limit=5)
    assert len(claimed) == 1
    assert claimed[0].platform == "max"
    assert outbox.deserialize_replies(claimed[0].replies_json)[0].text == "ready"

    outbox.mark_delivery_sent(claimed[0])
    assert outbox.outbox_snapshot()["sent"] == 1


def test_delivery_failure_is_rescheduled(monkeypatch, tmp_path):
    dedupe, outbox, db_core = _reload(monkeypatch, tmp_path)
    _enqueue(dedupe, outbox, platform="max", event_key="max-event-2", user_id=43, text="retry me")

    item = outbox.claim_due_deliveries(limit=1)[0]
    outbox.reschedule_delivery(item, "transport down")

    with db_core.db() as conn:
        row = conn.execute(
            "SELECT status, attempts, last_error FROM messenger_delivery_outbox WHERE id=?",
            (item.id,),
        ).fetchone()
    assert row["status"] == "retry"
    assert int(row["attempts"]) == 1
    assert "transport down" in row["last_error"]


@pytest.mark.asyncio
async def test_retry_resumes_after_last_completed_reply(monkeypatch, tmp_path):
    dedupe, outbox, db_core = _reload(monkeypatch, tmp_path)
    from services.messenger.text_ui import MessengerReply

    event_key = "max-partial-bundle-1"
    payload = {"type": "message_created", "message": {"id": event_key}}
    assert dedupe.claim_inbound_event("max", event_key, payload) is True
    assert outbox.persist_reply_bundle(
        platform="max",
        external_user_id="max-55",
        canonical_user_id=55,
        event_key=event_key,
        replies=[MessengerReply(text="first"), MessengerReply(text="second")],
        action="menu",
    ) is True

    sent: list[str] = []
    fail_second_once = True

    async def fake_send_reply_bundle(platform, external_user_id, canonical_user_id, replies):
        nonlocal fail_second_once
        assert platform == "max"
        assert external_user_id == "max-55"
        assert canonical_user_id == 55
        assert len(replies) == 1
        text = replies[0].text
        sent.append(text)
        if text == "second" and fail_second_once:
            fail_second_once = False
            raise RuntimeError("synthetic second reply failure")

    monkeypatch.setattr(outbox, "send_reply_bundle", fake_send_reply_bundle)
    first_lease = outbox.claim_due_deliveries(limit=1)[0]
    with pytest.raises(RuntimeError, match="synthetic second reply failure"):
        await outbox._deliver_one(first_lease)

    assert sent == ["first", "second"]
    assert outbox.reply_progress_index(first_lease.id) == 1
    outbox.reschedule_delivery(first_lease, "synthetic second reply failure")
    with db_core.db() as conn:
        conn.execute(
            "UPDATE messenger_delivery_outbox SET available_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", first_lease.id),
        )

    second_lease = outbox.claim_due_deliveries(limit=1)[0]
    await outbox._deliver_one(second_lease)

    assert sent == ["first", "second", "second"]
    assert outbox.reply_progress_index(second_lease.id) == 2
    assert outbox.outbox_snapshot()["sent"] == 1


def test_stale_sending_lease_is_reclaimed_after_worker_crash(monkeypatch, tmp_path):
    dedupe, outbox, db_core = _reload(monkeypatch, tmp_path)
    _enqueue(dedupe, outbox, platform="vk", event_key="vk-crash-1", user_id=44, text="recover")

    first = outbox.claim_due_deliveries(limit=1, lock_ttl_sec=30)
    assert len(first) == 1
    with db_core.db() as conn:
        conn.execute(
            "UPDATE messenger_delivery_outbox SET locked_at=? WHERE id=?",
            ("2000-01-01T00:00:00+00:00", first[0].id),
        )

    recovered = outbox.claim_due_deliveries(limit=1, lock_ttl_sec=30)
    assert len(recovered) == 1
    assert recovered[0].id == first[0].id
    assert recovered[0].lock_token != first[0].lock_token


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk", "max"])
async def test_callback_retry_cannot_acknowledge_uncommitted_start(monkeypatch, tmp_path, platform):
    import asyncio
    from threading import Event

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from runtime import messenger_ingress as ingress
    from runtime import messenger_webhooks as routes

    _, _, db_core = _reload(monkeypatch, tmp_path)
    monkeypatch.setattr(ingress.settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(ingress.settings, "VK_SECRET", "fixture-secret")
    monkeypatch.setattr(ingress.settings, "MAX_WEBHOOK_SECRET", "fixture-secret")
    real_handler = ingress.handle_incoming_text
    claimed, release = Event(), Event()
    calls = []

    def interrupted_then_real(user_id, **kwargs):
        calls.append(user_id)
        if len(calls) == 1:
            claimed.set()
            assert release.wait(5)
            raise RuntimeError("local fixture: interrupted before business processing")
        return real_handler(user_id, **kwargs)

    monkeypatch.setattr(ingress, "handle_incoming_text", interrupted_then_real)
    app = web.Application()
    routes._register_vk_routes(app)
    routes._register_max_routes(app)
    vk = {
        "type": "message_new", "group_id": 123, "secret": "fixture-secret", "event_id": "start-vk",
        "object": {"message": {"from_id": 42, "peer_id": 42, "id": 10, "date": 1700000000, "text": "/start"}},
    }
    max_update = {
        "update_type": "message_created", "timestamp": 1700000000000,
        "message": {"sender": {"user_id": 42}, "recipient": {"chat_id": 7},
                    "body": {"mid": "start-max", "text": "/start"}},
    }
    async with TestClient(TestServer(app)) as client:
        async def submit():
            return await client.post(f"/webhooks/{platform}", json=vk if platform == "vk" else max_update,
                                     headers={"X-Max-Bot-Api-Secret": "fixture-secret"})

        async def submit_overlap():
            try:
                assert await asyncio.to_thread(claimed.wait, 5)
                return await submit()
            finally:
                release.set()

        response, duplicate = await asyncio.gather(submit(), submit_overlap())
        assert duplicate.status == 503
        assert response.status == 503
        assert (await submit()).status == 200
        assert (await submit()).status == 200

    assert len(calls) == 2
    with db_core.db() as conn:
        states = conn.execute("SELECT status, attempts FROM messenger_webhook_events").fetchall()
        bundles = conn.execute("SELECT replies_json, status FROM messenger_delivery_outbox").fetchall()
    assert [(row["status"], row["attempts"]) for row in states] == [("completed", 2)]
    assert len(bundles) == 1 and bundles[0]["status"] == "pending"
    assert any(reply["text"] for reply in json.loads(bundles[0]["replies_json"]))


@pytest.mark.asyncio
@pytest.mark.parametrize("old_result", ["failure", "reply"])
async def test_vk_callback_retired_attempt_cannot_commit_or_reopen(monkeypatch, tmp_path, old_result):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from threading import Event

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    from runtime import messenger_ingress as ingress
    from runtime import messenger_webhooks as routes
    from services.messenger.text_ui_router import MessengerReply

    dedupe, _, db_core = _reload(monkeypatch, tmp_path)
    monkeypatch.setattr(ingress.settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(ingress.settings, "VK_SECRET", "fixture-secret")
    now = datetime.now(UTC)
    monkeypatch.setattr(dedupe, "utc_now", lambda: now)
    real_handler = ingress.handle_incoming_text
    claimed, release = Event(), Event()
    calls = []

    def interrupted_then_real(user_id, **kwargs):
        calls.append(user_id)
        if len(calls) != 1:
            return real_handler(user_id, **kwargs)
        claimed.set()
        assert release.wait(5)
        if old_result == "failure":
            raise RuntimeError("retired worker failed")
        return int(user_id), [MessengerReply(text="Ответ старой попытки")]

    monkeypatch.setattr(ingress, "handle_incoming_text", interrupted_then_real)
    app = web.Application()
    routes._register_vk_routes(app)
    vk = {
        "type": "message_new", "group_id": 123, "secret": "fixture-secret", "event_id": "start-vk",
        "object": {"message": {"from_id": 42, "peer_id": 42, "id": 10, "date": 1700000000, "text": "/start"}},
    }
    async with TestClient(TestServer(app)) as client:
        async def submit():
            return await client.post("/webhooks/vk", json=vk)

        async def recovery():
            nonlocal now
            try:
                assert await asyncio.to_thread(claimed.wait, 5)
                now += timedelta(seconds=121)
                return await submit()
            finally:
                release.set()

        retired, current = await asyncio.gather(submit(), recovery())
        assert current.status == 200
        assert retired.status == 503
        assert (await submit()).status == 200
    assert len(calls) == 2
    with db_core.db() as conn:
        states = conn.execute("SELECT status, attempts FROM messenger_webhook_events").fetchall()
        bundles = conn.execute("SELECT replies_json FROM messenger_delivery_outbox").fetchall()
    assert [(row["status"], row["attempts"]) for row in states] == [("completed", 2)]
    assert len(bundles) == 1 and "Ответ старой попытки" not in bundles[0]["replies_json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk", "max"])
async def test_messenger_storage_outage_preserves_provider_retry(monkeypatch, tmp_path, caplog, platform):
    import sqlite3

    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from psycopg import OperationalError

    from runtime import messenger_ingress as ingress
    from runtime import messenger_webhooks as routes

    _, _, db_core = _reload(monkeypatch, tmp_path)
    monkeypatch.setattr(ingress.settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(ingress.settings, "VK_SECRET", "fixture-secret")
    monkeypatch.setattr(ingress.settings, "MAX_WEBHOOK_SECRET", "fixture-secret")
    claim = ingress.try_claim_inbound_event
    unavailable = True

    def claim_after_restart(*args):
        if unavailable:
            error = sqlite3.DatabaseError if platform == "vk" else OperationalError
            raise error("do-not-log-storage-connection-details")
        return claim(*args)

    monkeypatch.setattr(ingress, "try_claim_inbound_event", claim_after_restart)
    app = web.Application()
    routes._register_vk_routes(app)
    routes._register_max_routes(app)
    vk = {
        "type": "message_new", "group_id": 123, "secret": "fixture-secret", "event_id": "start-vk",
        "object": {"message": {"from_id": 42, "peer_id": 42, "id": 10, "date": 1700000000, "text": "/start"}},
    }
    max_update = {
        "update_type": "message_created", "timestamp": 1700000000000,
        "message": {"sender": {"user_id": 42}, "recipient": {"chat_id": 7},
                    "body": {"mid": "start-max", "text": "/start"}},
    }
    payload = vk if platform == "vk" else max_update
    async with TestClient(TestServer(app)) as client:
        async def submit():
            return await client.post(f"/webhooks/{platform}", json=payload,
                                     headers={"X-Max-Bot-Api-Secret": "fixture-secret"})

        response = await submit()
        assert response.status == 503
        if platform == "vk":
            assert await response.text() == "retry"
        else:
            assert await response.json() == {"ok": False, "error": "retry"}
        assert "do-not-log-storage-connection-details" not in caplog.text
        unavailable = False
        assert (await submit()).status == 200
        assert (await submit()).status == 200

    with db_core.db() as conn:
        states = conn.execute("SELECT status, attempts FROM messenger_webhook_events").fetchall()
        bundles = conn.execute("SELECT replies_json FROM messenger_delivery_outbox").fetchall()
    assert [(row["status"], row["attempts"]) for row in states] == [("completed", 1)]
    assert len(bundles) == 1
