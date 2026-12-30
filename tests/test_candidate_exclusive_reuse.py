from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.methods import DeleteWebhook, GetUpdates, SendMessage, SendInvoice
import pytest

from core import candidate_access as access
from core.telegram_bot import ResilientBot
from runtime import messenger_ingress_reliability as ingress
from runtime import messenger_webhooks
from runtime.messenger_max_sender import MaxBotSender
from runtime.messenger_vk_sender import VkBotSender
from runtime.messenger_senders import VkBotSender as PublicVkBotSender


@pytest.fixture
def exclusive(monkeypatch, tmp_path):
    sha = "a" * 40
    for key, value in {
        "APP_ENV": "stage", "METRO_CANDIDATE_EXCLUSIVE_REUSE": "1",
        "METRO_CANDIDATE_PROOF_ENABLED": "1",
        "METRO_CANDIDATE_PROOF_ACTORS": '{"telegram":["11"],"vk":["12"],"max":["13"]}',
        "METRO_DB_ENGINE": "postgres", "TELEGRAM_TRANSPORT": "polling",
        "PAYMENT_HTTP_ENABLED": "0", "TELEGRAM_STARS_ENABLED": "0", "AI_ENABLED": "0",
        "PREWARM_ENABLED": "0", "PRIVACY_EXPORT_HTTP_ENABLED": "0", "GROWTH_AD_EXECUTION_ENABLED": "0",
        "SOVEREIGN_ENABLED": "0", "TELEGRAM_WEBHOOK_ENABLED": "0",
        "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED": "0", "LOAD_DOTENV": "0",
        "METRO_WRITABLE_ROOT": str(tmp_path),
    }.items():
        monkeypatch.setenv(key, value)
    for name in ("PAY_PROVIDER_TOKEN", "YOOKASSA_SHOP_ID", "YOOKASSA_SECRET_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    payload = {"mode": "exclusive-candidate", "sha": sha, "issued_at": 1000, "expires_at": 1600,
               "retired_pid": 999999999}
    monkeypatch.setattr(access, "BOOTED_RELEASE_SHA", sha)
    monkeypatch.setattr(access, "time", lambda: 1200)
    monkeypatch.setattr(access, "_read_lease", lambda: payload)
    return payload


@pytest.mark.parametrize("kind", ["good", "wrong-sha", "expired", "too-long", "old-service-alive", "prod", "payment", "many-actors"])
def test_exclusive_startup_requires_exact_lease_and_noncommercial_flags(exclusive, monkeypatch, kind):
    if kind == "wrong-sha":
        exclusive["sha"] = "b" * 40
    if kind == "expired":
        exclusive["expires_at"] = 1200
    if kind == "too-long":
        exclusive["expires_at"] = 2801
    if kind == "old-service-alive":
        exclusive["retired_pid"] = 1  # invalid and never considered a retired service
    if kind == "prod":
        monkeypatch.setenv("APP_ENV", "prod")
    if kind == "payment":
        monkeypatch.setenv("PAYMENT_HTTP_ENABLED", "1")
    if kind == "many-actors":
        monkeypatch.setenv("METRO_CANDIDATE_PROOF_ACTORS", '{"telegram":["11","99"],"vk":["12"],"max":["13"]}')
    if kind == "good":
        access.validate_exclusive_startup()
    else:
        with pytest.raises(access.CandidateAccessBlocked):
            access.validate_exclusive_startup()


def _message(actor, chat_id=None, chat_type="private"):
    return SimpleNamespace(message=SimpleNamespace(
        from_user=SimpleNamespace(id=actor),
        chat=SimpleNamespace(id=actor if chat_id is None else chat_id, type=chat_type)),
        callback_query=None)


@pytest.mark.asyncio
async def test_polling_never_hands_foreign_update_batch_to_aiogram_offset(exclusive, monkeypatch):
    # The canonical Bot API owner validates *before* Dispatcher yields an
    # update and increases the getUpdates offset.
    result = [_message(11), _message(99)]
    upstream = AsyncMock(return_value=result)
    monkeypatch.setattr(Bot, "__call__", upstream)
    bot = ResilientBot(token="12345:fixture")
    try:
        method = GetUpdates(offset=10)
        with pytest.raises(access.CandidateAccessBlocked):
            await bot(method)
        assert method.offset == 10
        assert upstream.await_count == 1
        upstream.return_value = [_message(11)]
        assert await bot(method) == upstream.return_value
        upstream.reset_mock()
        with pytest.raises(access.CandidateAccessBlocked):
            await bot(SendMessage(chat_id=99, text="must not send"))
        upstream.assert_not_called()
        assert await bot(SendMessage(chat_id=11, text="test")) == upstream.return_value
    finally:
        await bot.session.close()



@pytest.mark.asyncio
async def test_trial_refuses_invoice_and_pending_update_drop_even_for_designated_actor(exclusive, monkeypatch):
    upstream = AsyncMock(return_value=True)
    monkeypatch.setattr(Bot, "__call__", upstream)
    bot = ResilientBot(token="12345:fixture")
    try:
        for method in (SendInvoice(chat_id=11, title="test", description="test", payload="fixture", currency="XTR", prices=[]),
                       DeleteWebhook(drop_pending_updates=True)):
            with pytest.raises(access.CandidateAccessBlocked):
                await bot(method)
        upstream.assert_not_called()
        assert await bot(DeleteWebhook(drop_pending_updates=False)) is True
    finally:
        await bot.session.close()

@pytest.mark.parametrize("kind", ["group", "foreign", "unknown", "callback"])
def test_telegram_requires_private_known_update(exclusive, kind):
    if kind == "group":
        update = _message(11, chat_id=-200, chat_type="group")
    elif kind == "foreign":
        update = _message(99)
    elif kind == "unknown":
        update = SimpleNamespace(message=None, callback_query=None)
    else:
        update = SimpleNamespace(message=None, callback_query=SimpleNamespace(
            from_user=SimpleNamespace(id=11), message=_message(11).message))
    if kind == "callback":
        access.require_telegram_candidate_batch([update])
    else:
        with pytest.raises(access.CandidateAccessBlocked):
            access.require_telegram_candidate_batch([update])


@pytest.mark.asyncio
@pytest.mark.parametrize("platform,kind", [
    ("vk", "allowed"), ("vk", "foreign"), ("vk", "group"), ("vk", "confirmation"), ("vk", "fallback"),
    ("max", "allowed"), ("max", "foreign"), ("max", "group"), ("max", "fallback"),
])
async def test_provider_retry_preserves_other_users_and_allows_only_private_designated_actor(exclusive, monkeypatch, platform, kind):
    monkeypatch.setattr(ingress.legacy, "_vk_secret_ok", lambda payload: True)
    monkeypatch.setattr(ingress.legacy, "_max_secret_ok", lambda request, payload: True)
    legacy = AsyncMock(return_value=SimpleNamespace(status=200))
    monkeypatch.setattr(ingress.legacy, f"{platform}_webhook", legacy)
    failures = AsyncMock()
    monkeypatch.setattr(ingress, "_record_extraction_failure", failures)
    actor = 99 if kind == "foreign" else (12 if platform == "vk" else 13)
    if platform == "vk":
        message = {"peer_id": 2000000012 if kind == "group" else actor, "text": "start"}
        if kind != "fallback":
            message["from_id"] = actor
        payload = {"type": "confirmation"} if kind == "confirmation" else {"type": "message_new", "object": {"message": message}}
    else:
        message = {"body": {"text": "start"}, "recipient": {"chat_type": "chat" if kind == "group" else "dialog"}}
        if kind != "fallback":
            message["sender"] = {"user_id": actor}
        payload = {"update_type": "message_created", "message": message, "chat_id": actor}
    req = SimpleNamespace(text=AsyncMock(return_value=json.dumps(payload)), headers={}, query={})
    out = await getattr(ingress, f"{platform}_webhook")(req)
    if kind in {"allowed", "confirmation"}:
        assert out.status == 200
        legacy.assert_awaited_once()
    else:
        assert out.status == 503
        legacy.assert_not_called()
        failures.assert_not_called()


@pytest.mark.asyncio
async def test_other_provider_message_is_blocked_before_credentials_or_upload(exclusive, monkeypatch):
    for platform, cls in (("vk", VkBotSender), ("vk", PublicVkBotSender), ("max", MaxBotSender)):
        sender = cls()
        monkeypatch.setattr(sender, "_token", lambda: pytest.fail("must not access credential"))
        with pytest.raises(access.CandidateAccessBlocked):
            await sender.send_text("99", "not a test actor")


@pytest.mark.asyncio
async def test_payment_webhook_is_never_acknowledged_in_maintenance(exclusive):
    response = await messenger_webhooks._candidate_payment_unavailable(SimpleNamespace())
    assert response.status == 503
    assert response.headers["Retry-After"] == "60"


@pytest.mark.parametrize("kind", ["ok", "escape", "symlink", "missing", "writable", "owner", "bad-json", "array", "too-large"])
def test_root_controlled_lease_file_admission(tmp_path, monkeypatch, kind):
    import os
    from pathlib import Path

    root = tmp_path / "candidate"
    root.mkdir()
    guard = root / "guard"
    guard.mkdir()
    path = guard / "lease.json"
    payload = json.dumps({"sha": "a" * 40, "mode": "exclusive-candidate"})
    path.write_text(payload)
    monkeypatch.setenv("METRO_WRITABLE_ROOT", str(root))
    monkeypatch.setenv("METRO_CANDIDATE_LEASE_PATH", str(path))
    original = Path.stat

    def pretend_root(self, *args, **kwargs):
        stat = original(self, *args, **kwargs)
        if self in {path, guard}:
            fields = list(stat)
            fields[4] = 1000 if kind == "owner" and self == path else 0
            return os.stat_result(fields)
        return stat

    monkeypatch.setattr(Path, "stat", pretend_root)
    if kind == "escape":
        outside = tmp_path / "outside.json"
        outside.write_text(payload)
        monkeypatch.setenv("METRO_CANDIDATE_LEASE_PATH", str(outside))
    elif kind == "symlink":
        path.unlink()
        elsewhere = guard / "real.json"
        elsewhere.write_text(payload)
        path.symlink_to(elsewhere)
    elif kind == "missing":
        path.unlink()
    elif kind == "writable":
        path.chmod(0o666)
    elif kind == "bad-json":
        path.write_text("invalid")
    elif kind == "array":
        path.write_text("[]")
    elif kind == "too-large":
        path.write_text("x" * 2050)
    if kind == "ok":
        assert access._read_lease()["sha"] == "a" * 40
    else:
        with pytest.raises(access.CandidateAccessBlocked):
            access._read_lease()


@pytest.mark.parametrize("key,value", [
    ("METRO_DB_ENGINE", "sqlite"), ("LOAD_DOTENV", "1"), ("TELEGRAM_TRANSPORT", "webhook"),
    ("GROWTH_AD_EXECUTION_ENABLED", "1"), ("PRIVACY_EXPORT_HTTP_ENABLED", "1"),
    ("YOOKASSA_SECRET_KEY", "fixture"), ("OPENAI_API_KEY", "fixture"),
    ("METRO_CANDIDATE_PROOF_ENABLED", "0"),
])
def test_exclusive_runtime_rejects_all_commercial_and_unsafe_startup_settings(exclusive, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(access.CandidateAccessBlocked):
        access.validate_exclusive_startup()


def test_exclusive_runtime_will_not_start_with_current_process_alive(exclusive):
    import os
    exclusive["retired_pid"] = os.getpid()
    with pytest.raises(access.CandidateAccessBlocked, match="still exists"):
        access.validate_exclusive_startup()


@pytest.mark.asyncio
async def test_exclusive_webhook_listener_does_not_expose_payment_or_growth_routes(exclusive, monkeypatch):
    from aiohttp import ClientSession

    monkeypatch.setattr(messenger_webhooks, "payment_http_enabled", lambda: False)
    monkeypatch.setattr(messenger_webhooks, "privacy_export_http_enabled", lambda: False)
    monkeypatch.setattr(messenger_webhooks, "max_webhook_enabled", lambda: True)
    monkeypatch.setattr(messenger_webhooks, "vk_webhook_enabled", lambda: True)
    monkeypatch.setattr(messenger_webhooks, "http_ingress_enabled", lambda: True)
    monkeypatch.setattr(messenger_webhooks, "_resolve_ingress_bind", lambda **_: ("127.0.0.1", 0))
    monkeypatch.setattr(messenger_webhooks, "start_delivery_worker", lambda: None)
    monkeypatch.setattr(messenger_webhooks, "stop_delivery_worker", AsyncMock())
    runtime = await messenger_webhooks.start_messenger_webhook_runtime()
    assert runtime is not None
    try:
        # The real local listener must return a retry status instead of
        # acknowledging a production settlement to the isolated database.
        port = runtime.site._server.sockets[0].getsockname()[1]
        async with ClientSession() as session:
            async with session.post(f"http://127.0.0.1:{port}/pay/yookassa/webhook", json={}) as response:
                assert response.status == 503
            async with session.get(f"http://127.0.0.1:{port}/pay/yookassa") as response:
                assert response.status == 503
            async with session.get(f"http://127.0.0.1:{port}/pay/r/ad_1") as response:
                assert response.status == 404
    finally:
        await runtime.stop()


def test_scheduled_demo_requires_explicit_root_lease_and_exact_actor(exclusive, monkeypatch):
    assert access.candidate_demo_scope() is None
    exclusive["scheduled_demo"] = True
    scope = access.candidate_demo_scope()
    assert scope is not None and scope.actor_id == 11 and scope.expires_at == 1600
    assert scope.accepts(11, 1500) and not scope.accepts(12, 1500)
    assert not scope.accepts(11, 1599)
    exclusive["scheduled_demo"] = "true"
    assert access.candidate_demo_scope() is None
    exclusive["scheduled_demo"] = True
    monkeypatch.setattr(access, "time", lambda: 1600)
    with pytest.raises(access.CandidateAccessBlocked):
        access.candidate_demo_scope()


@pytest.mark.asyncio
async def test_exclusive_engine_claims_only_designated_demo_and_reminder(exclusive, monkeypatch, tmp_path, isolated_job_db):
    from core import engine as engine_module
    from services.db import db
    from services.db_writer import start_db_writer, stop_db_writer
    from services.jobs import add_job

    exclusive["scheduled_demo"] = True
    due = "1970-01-01T00:20:00+00:00"
    audio = tmp_path / "demo.mp3"
    audio.write_bytes(b"synthetic")
    monkeypatch.setattr(engine_module, "pick_demo_file", lambda kind: audio)
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: due)
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")
    assert add_job(11, "demo_send", due, {"kind": "work"})
    assert add_job(11, "demo_reminder", due, {"kind": "work"})
    assert add_job(12, "demo_send", due, {"kind": "home"})
    assert add_job(11, "funnel_offer", due, {"kind": "home"})
    assert add_job(11, "demo_send", "1970-01-01T00:01:00+00:00", {"kind": "home"})
    bot = SimpleNamespace(send_message=AsyncMock())
    start_db_writer()
    try:
        await engine_module.Engine().tick(bot)
    finally:
        await stop_db_writer()
    assert [call.args[0] for call in bot.send_message.await_args_list] == [11, 11]
    assert "Перед прослушиванием" in bot.send_message.await_args_list[0].args[1]
    with db() as conn:
        rows = conn.execute("SELECT user_id, job_type, done_at, locked_at FROM jobs ORDER BY id").fetchall()
    assert [bool(row["done_at"]) for row in rows] == [True, True, False, False, False]
    assert not any(row["locked_at"] for row in rows)


@pytest.mark.asyncio
async def test_exclusive_scheduler_starts_only_existing_engine_owner(exclusive, monkeypatch):
    from core.engine import engine
    from services import scheduler
    from services import auto_audio
    from core.runtime import self_healing
    import asyncio

    exclusive["scheduled_demo"] = True
    tick = AsyncMock()
    monkeypatch.setattr(engine, "tick", tick)
    monkeypatch.setattr(auto_audio, "tick", AsyncMock(side_effect=AssertionError("ordinary audio worker forbidden")))
    monkeypatch.setattr(self_healing, "SelfHealingEngine", lambda: (_ for _ in ()).throw(AssertionError("ordinary healing forbidden")))
    bot = SimpleNamespace()
    scheduler.start_scheduler(bot)
    try:
        for _ in range(20):
            if tick.await_count:
                break
            await asyncio.sleep(.1)
        tick.assert_awaited()
        assert scheduler.candidate_demo_scheduler_ready()
        assert not scheduler.get_precise_scheduler()._running
        assert scheduler.scheduler_health_snapshot()["scheduler_profile"] == "exclusive_demo"
    finally:
        await scheduler.stop_scheduler()


@pytest.mark.asyncio
async def test_exclusive_engine_revalidates_current_actor_at_effect_boundary(exclusive):
    from core import engine as engine_module
    exclusive["scheduled_demo"] = True
    bot = SimpleNamespace(send_message=AsyncMock())
    for uid, kind in ((12, "demo_send"), (11, "funnel_offer")):
        job = engine_module.Job(id=1, user_id=uid, job_type=kind, run_at_utc="2026-12-22T21:00:00+00:00", payload="{}")
        with pytest.raises(access.CandidateAccessBlocked):
            await engine_module.Engine()._execute_job(bot, job, {})
    bot.send_message.assert_not_called()


def test_candidate_actor_outside_database_range_is_not_admitted(exclusive, monkeypatch):
    exclusive["scheduled_demo"] = True
    monkeypatch.setenv("METRO_CANDIDATE_PROOF_ACTORS", '{"telegram":["9223372036854775808"],"vk":["12"],"max":["13"]}')
    with pytest.raises(access.CandidateAccessBlocked, match="database identity range"):
        access.candidate_demo_scope()


@pytest.mark.asyncio
async def test_exclusive_engine_does_not_claim_any_jobs_without_scheduler_authorization(exclusive, monkeypatch):
    from core import engine as engine_module
    claim = AsyncMock(side_effect=AssertionError("unrestricted queue claim forbidden"))
    monkeypatch.setattr(engine_module, "claim_due_jobs", claim)
    await engine_module.Engine().tick(SimpleNamespace())
    claim.assert_not_called()


@pytest.mark.parametrize("mode", ["normal", "no-task", "stopped", "stale-loop", "stuck-owner", "fresh-owner", "idle"])
def test_candidate_demo_requires_recent_worker_and_engine_progress(exclusive, monkeypatch, mode):
    from services import scheduler
    monkeypatch.setattr(scheduler.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(scheduler, "exclusive_candidate_enabled", lambda: mode != "normal")
    monkeypatch.setattr(scheduler, "_bg_task", None if mode == "no-task" else SimpleNamespace(done=lambda: mode == "stopped"))
    monkeypatch.setattr(scheduler, "_bg_started_at_monotonic", 90.0)
    monkeypatch.setattr(scheduler, "_bg_last_tick_at_monotonic", 91.0 if mode == "stale-loop" else 99.0)
    owner = {} if mode == "idle" else {"engine.tick": SimpleNamespace(done=lambda: False)}
    monkeypatch.setattr(scheduler, "_owner_tasks", owner)
    monkeypatch.setattr(scheduler, "_owner_started_at", {"engine.tick": 90.0 if mode == "stuck-owner" else 99.0})
    assert scheduler.candidate_demo_scheduler_ready() is (mode in {"fresh-owner", "idle"})


@pytest.mark.asyncio
async def test_provider_worker_revalidates_lease_and_rejects_foreign_prewarm(exclusive, monkeypatch, tmp_path):
    from runtime import messenger_demo_prewarm as prewarm
    source = tmp_path / "demo.ogg"
    source.write_bytes(b"fixture")
    monkeypatch.setattr(prewarm, "pick_demo_file", lambda *_: pytest.fail("foreign prewarm must not touch audio"))
    with pytest.raises(access.CandidateAccessBlocked):
        await prewarm.prewarm_selected_demo_media(platform="vk", external_user_id="99", action="demo_work")
    monkeypatch.setattr(access, "time", lambda: exclusive["expires_at"])
    with pytest.raises(access.CandidateAccessBlocked):
        access.candidate_guarded_call(lambda: pytest.fail("expired candidate must not call provider"))


def test_provider_transport_retry_never_starts_after_exclusive_lease_expires(exclusive, monkeypatch):
    from services.messenger import provider_transport
    attempts = []
    def operation():
        attempts.append("attempt")
        if len(attempts) == 1:
            raise TimeoutError("synthetic provider timeout")
        return {"ok": True}
    def expire(_seconds):
        monkeypatch.setattr(access, "time", lambda: exclusive["expires_at"])
    monkeypatch.setattr(provider_transport.time, "sleep", expire)
    with pytest.raises(access.CandidateAccessBlocked):
        provider_transport._with_retries(operation, retries=3)
    assert attempts == ["attempt"]


@pytest.mark.asyncio
async def test_double_listened_delivers_post_scale_once_in_scoped_lease(exclusive, monkeypatch, isolated_job_db):
    """The actual callback used to delete its pending POST job on a repeat."""
    from datetime import datetime, timezone
    from core import engine as engine_module
    from handlers.mood_flow import done
    from services.db import db
    from services.db_writer import start_db_writer, stop_db_writer
    from services.mood import get_or_create_demo_session, mark_audio_sent, set_pre
    from services.jobs import add_job

    exclusive["scheduled_demo"] = True
    sid = get_or_create_demo_session(11, kind="work", day="2026-12-23")
    set_pre(sid, 0)
    mark_audio_sent(sid)
    monkeypatch.setattr(done, "safe_answer_callback", AsyncMock())
    monkeypatch.setattr(done, "utc_now", lambda: datetime.fromtimestamp(1200, timezone.utc))
    monkeypatch.setattr(engine_module, "utc_now_iso", lambda: "1970-01-01T00:20:02+00:00")
    monkeypatch.setenv("ENGINE_TICK_MIN_INTERVAL", "0")
    from aiogram.types import CallbackQuery, Chat, Message, User
    from services.messenger.entrypoints import register_user_entry
    register_user_entry(11, platform="telegram", external_user_id="11")
    user=User(id=11,is_bot=False,first_name="Synthetic")
    message=Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(id=11,type="private"),from_user=user)
    monkeypatch.setattr(Message, "answer", AsyncMock())
    cb=CallbackQuery(id="test",from_user=user,message=message,chat_instance="test",data=f"mood:done:{sid}")
    await done.mood_done(cb)
    await done.mood_done(cb)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE job_type='post_prompt' AND done_at IS NULL").fetchone()[0] == 1
    assert add_job(11, "funnel_offer", "1970-01-01T00:20:01+00:00", {"kind": "work"})
    bot = SimpleNamespace(send_message=AsyncMock())
    start_db_writer()
    try:
        worker = engine_module.Engine()
        await worker.tick(bot)
        await done.mood_done(cb)
        await worker.tick(bot)
    finally:
        await stop_db_writer()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == 11
    assert "после прослушивания" in bot.send_message.await_args.args[1]
    buttons = bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
    assert any(btn.callback_data == f"mood:post:{sid}:0" for row in buttons for btn in row)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE job_type='funnel_offer' AND done_at IS NULL").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM jobs WHERE job_type='post_prompt'").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["foreign", "paid", "unsent", "rated", "invalid"])
async def test_exclusive_post_prompt_fails_closed_for_non_demo_sessions(exclusive, mode):
    from core import engine as engine_module
    from services.mood import create_session, mark_audio_sent, set_pre, set_post

    exclusive["scheduled_demo"] = True
    uid = 12 if mode == "foreign" else 11
    sid = create_session(uid, kind="work", source="auto" if mode == "paid" else "demo", day="2026-12-23")
    set_pre(sid, 0)
    if mode != "unsent":
        mark_audio_sent(sid)
    if mode == "rated":
        set_post(sid, 0)
    payload = {"session_id": "invalid" if mode == "invalid" else str(sid)}
    job = engine_module.Job(1, 11, "post_prompt", "1970-01-01T00:20:01+00:00", "{}")
    bot = SimpleNamespace(send_message=AsyncMock())
    with pytest.raises(access.CandidateAccessBlocked):
        await engine_module.Engine()._execute_job(bot, job, payload)
    bot.send_message.assert_not_called()
