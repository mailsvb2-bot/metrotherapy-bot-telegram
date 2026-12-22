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
