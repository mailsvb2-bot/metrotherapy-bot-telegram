from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.asyncio
async def test_vk_preflight_runs_real_confirmation_without_messaging(monkeypatch, capsys):
    from runtime import messenger_ingress as ingress
    from runtime import messenger_webhooks as routes
    from scripts import check_vk_webhook_runtime as check

    local = SimpleNamespace(
        VK_GROUP_ID="42",
        VK_SECRET="fixture-callback-secret",
        VK_GROUP_TOKEN="fixture-community-token",
        VK_CONFIRMATION_TOKEN="expected-code",
        MESSENGER_PUBLIC_BASE_URL="https://example.invalid",
        MESSENGER_WEBHOOK_HOST="127.0.0.1",
        MESSENGER_WEBHOOK_PORT=0,
        TELEGRAM_WEBHOOK_PORT=61897,
    )
    deployed = SimpleNamespace(**vars(local))
    monkeypatch.setattr(routes, "settings", deployed)
    monkeypatch.setattr(check, "settings", local)
    monkeypatch.setattr(ingress, "settings", deployed)
    monkeypatch.setenv("VK_WEBHOOK_ENABLED", "1")
    monkeypatch.setenv("PAYMENT_HTTP_ENABLED", "0")
    monkeypatch.setenv("MAX_WEBHOOK_ENABLED", "0")
    monkeypatch.setenv("PRIVACY_EXPORT_HTTP_ENABLED", "0")
    monkeypatch.setenv("TELEGRAM_TRANSPORT", "polling")
    monkeypatch.setenv("TELEGRAM_WEBHOOK_ENABLED", "0")
    monkeypatch.setattr(routes, "start_delivery_worker", lambda: None)
    monkeypatch.setattr(routes, "stop_delivery_worker", AsyncMock())

    def unexpected_processing(*args, **kwargs):
        pytest.fail("confirmation must not create user data or send a reply")

    monkeypatch.setattr(ingress, "_process_and_persist", unexpected_processing)

    runtime = await routes.start_messenger_webhook_runtime()
    assert runtime is not None
    try:
        local.MESSENGER_WEBHOOK_PORT = runtime.runner.addresses[0][1]
        deployed.MESSENGER_WEBHOOK_PORT = local.MESSENGER_WEBHOOK_PORT
        assert local.TELEGRAM_WEBHOOK_PORT != local.MESSENGER_WEBHOOK_PORT
        assert await asyncio.to_thread(check.main) == 0
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=OK\n"

        deployed.VK_CONFIRMATION_TOKEN = "old-code"
        assert await asyncio.to_thread(check.main) == 1
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=CONFIRMATION_MISMATCH\n"

        # Reconfiguring the deployed VK community is not a token mismatch:
        # the running app must refuse a confirmation for the wrong community.
        deployed.VK_CONFIRMATION_TOKEN = local.VK_CONFIRMATION_TOKEN
        local.VK_GROUP_ID = "43"
        assert await asyncio.to_thread(check.main) == 1
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=HTTP_403\n"
        local.VK_GROUP_ID = "42"

        # A restart with an occupied ingress port fails; it must not start
        # another delivery worker, and the original confirmation still works.
        start_worker = Mock()
        monkeypatch.setattr(routes, "start_delivery_worker", start_worker)
        with pytest.raises(OSError):
            await routes.start_messenger_webhook_runtime()
        start_worker.assert_not_called()
        assert await asyncio.to_thread(check.main) == 0
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=OK\n"

        deployed.VK_SECRET = "old-secret"
        assert await asyncio.to_thread(check.main) == 1
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=HTTP_403\n"

        deployed.MESSENGER_WEBHOOK_HOST = "example.invalid"
        assert check.main() == 2
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=INGRESS_BIND_NOT_LOOPBACK\n"
    finally:
        await runtime.stop()

    # With the listener stopped, no false readiness from the former route.
    deployed.MESSENGER_WEBHOOK_HOST = "127.0.0.1"
    assert await asyncio.to_thread(check.main) == 1
    assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=LOCAL_CONNECTION_FAILED\n"


def test_explicit_disabled_vk_fails_before_network(monkeypatch):
    from scripts import check_vk_webhook_runtime as check

    monkeypatch.setenv("MESSENGER_WEBHOOK_ENABLED", "1")
    monkeypatch.setenv("VK_WEBHOOK_ENABLED", "0")
    assert check.run() == ("VK_ROUTE_DISABLED", 2)


@pytest.mark.asyncio
async def test_vk_confirmation_uses_the_same_listener_as_telegram(monkeypatch, capsys):
    from runtime import messenger_ingress as ingress
    from runtime import messenger_webhooks as routes
    from runtime import telegram_webhook_runtime as telegram
    from scripts import check_vk_webhook_runtime as check

    cfg = SimpleNamespace(
        VK_GROUP_ID="42",
        VK_SECRET="fixture-vk-secret",
        VK_GROUP_TOKEN="fixture-community-token",
        VK_CONFIRMATION_TOKEN="fixture-code",
        MESSENGER_PUBLIC_BASE_URL="https://example.invalid",
        MESSENGER_WEBHOOK_HOST="127.0.0.1",
        MESSENGER_WEBHOOK_PORT=0,
        TELEGRAM_WEBHOOK_HOST="127.0.0.1",
        TELEGRAM_WEBHOOK_PORT=0,
        TELEGRAM_WEBHOOK_PUBLIC_BASE_URL="https://example.invalid",
        TELEGRAM_WEBHOOK_SECRET_TOKEN="fixture-telegram-secret",
    )
    for owner in (ingress, routes, telegram, check):
        monkeypatch.setattr(owner, "settings", cfg)
    for name in ("PAYMENT_HTTP_ENABLED", "MAX_WEBHOOK_ENABLED", "PRIVACY_EXPORT_HTTP_ENABLED",
                 "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED"):
        monkeypatch.setenv(name, "0")
    monkeypatch.setenv("VK_WEBHOOK_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_TRANSPORT", "webhook")
    monkeypatch.setattr(routes, "start_delivery_worker", lambda: None)
    monkeypatch.setattr(routes, "stop_delivery_worker", AsyncMock())
    bot = SimpleNamespace(set_webhook=AsyncMock())
    dispatcher = SimpleNamespace(workflow_data={})

    runtime = await routes.start_messenger_webhook_runtime(bot=bot, dispatcher=dispatcher)
    assert runtime is not None
    try:
        cfg.MESSENGER_WEBHOOK_PORT = cfg.TELEGRAM_WEBHOOK_PORT = runtime.runner.addresses[0][1]
        bot.set_webhook.assert_awaited_once()
        paths = {resource.canonical for resource in runtime.runner.app.router.resources()}
        assert telegram.telegram_webhook_path() in paths
        assert telegram.telegram_legacy_webhook_path() not in paths
        assert await asyncio.to_thread(check.main) == 0
        assert capsys.readouterr().out == "VK_LOCAL_CONFIRMATION result=OK\n"
    finally:
        await runtime.stop()
