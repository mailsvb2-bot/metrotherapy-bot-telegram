from __future__ import annotations

import importlib


def _run(monkeypatch, **env):
    for key in {
        "APP_ENV",
        "TELEGRAM_TRANSPORT",
        "RUN_MODE",
        "TELEGRAM_WEBHOOK_ENABLED",
        "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED",
        "ALLOW_INSECURE_TELEGRAM_WEBHOOK",
        "MESSENGER_WEBHOOK_ENABLED",
        "MESSENGER_WEBHOOK_HOST",
        "MESSENGER_WEBHOOK_PORT",
        "MESSENGER_PUBLIC_BASE_URL",
        "PAYMENT_HTTP_ENABLED",
        "PAYMENT_PUBLIC_BASE_URL",
        "PRIVACY_EXPORT_HTTP_ENABLED",
        "PRIVACY_EXPORT_PUBLIC_BASE_URL",
        "PRIVACY_EXPORT_TOKEN_TTL_MINUTES",
        "PUBLIC_BASE_URL",
        "HEALTHCHECK_ENABLED",
        "HEALTHCHECK_HOST",
        "HEALTHCHECK_PORT",
        "METRO_DB_ENGINE",
        "DATABASE_URL",
        "METRO_DB_PATH",
        "LOG_PATH",
        "BOT_TOKEN",
        "ADMIN_IDS",
        "ADMIN_ID",
        "YOOKASSA_SHOP_ID",
        "YOOKASSA_SECRET_KEY",
        "YOOKASSA_TEST_SHOP_ID",
        "YOOKASSA_TEST_SECRET_KEY",
        "PAYMENT_CHECKOUT_SIGNING_KEY",
        "CHECKOUT_SIGNING_KEY",
    }:
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    mod = importlib.import_module("scripts.runtime_contract")
    importlib.reload(mod)
    return mod.run()


def test_runtime_contract_accepts_dev_defaults(monkeypatch):
    errors, warnings = _run(monkeypatch, APP_ENV="dev")

    assert errors == []


def test_runtime_contract_rejects_telegram_webhook(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="1",
        METRO_DB_ENGINE="postgres",
        DATABASE_URL="postgresql:///metrotherapy_test",
        LOG_PATH="/tmp/metrotherapy.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any("Telegram" in error or "TELEGRAM" in error for error in errors)


def test_runtime_contract_rejects_sqlite_prod(monkeypatch, tmp_path):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="0",
        METRO_DB_ENGINE="sqlite",
        METRO_DB_PATH=str(tmp_path / "state" / "data.db"),
        LOG_PATH="/tmp/metrotherapy.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any("METRO_DB_ENGINE" in error for error in errors)
    assert any("DATABASE_URL" in error for error in errors)


def test_runtime_contract_rejects_bad_database_url_scheme(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="0",
        METRO_DB_ENGINE="postgres",
        DATABASE_URL="sqlite:///tmp.db",
        LOG_PATH="/tmp/metrotherapy.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any("DATABASE_URL" in error for error in errors)


def test_runtime_contract_rejects_repo_relative_log_path(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="0",
        METRO_DB_ENGINE="postgres",
        DATABASE_URL="postgresql:///metrotherapy_test",
        LOG_PATH="logs/app.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any("LOG_PATH" in error for error in errors)


def test_runtime_contract_detects_messenger_health_port_collision(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="dev",
        MESSENGER_WEBHOOK_ENABLED="1",
        MESSENGER_WEBHOOK_HOST="127.0.0.1",
        MESSENGER_WEBHOOK_PORT="8082",
        MESSENGER_PUBLIC_BASE_URL="https://example.invalid",
        HEALTHCHECK_HOST="127.0.0.1",
        HEALTHCHECK_PORT="8082",
    )

    assert any("collide" in error for error in errors)


def test_runtime_contract_requires_privacy_export_in_prod(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="0",
        PRIVACY_EXPORT_HTTP_ENABLED="0",
        METRO_DB_ENGINE="postgres",
        DATABASE_URL="postgresql:///metrotherapy_test",
        LOG_PATH="/tmp/metrotherapy.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any("PRIVACY_EXPORT_HTTP_ENABLED" in error for error in errors)


def test_runtime_contract_accepts_privacy_export_as_http_ingress(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="dev",
        PAYMENT_HTTP_ENABLED="0",
        PRIVACY_EXPORT_HTTP_ENABLED="1",
        PRIVACY_EXPORT_PUBLIC_BASE_URL="https://example.invalid",
        PRIVACY_EXPORT_TOKEN_TTL_MINUTES="10",
        MAX_WEBHOOK_ENABLED="0",
        VK_WEBHOOK_ENABLED="0",
    )

    assert not any("PRIVACY_EXPORT" in error or "privacy export" in error for error in errors)
    assert not any("HTTP ingress is disabled" in warning for warning in warnings)


def test_runtime_contract_rejects_insecure_privacy_url_and_bad_ttl(monkeypatch):
    errors, warnings = _run(
        monkeypatch,
        APP_ENV="stage",
        PRIVACY_EXPORT_HTTP_ENABLED="1",
        PRIVACY_EXPORT_PUBLIC_BASE_URL="http://example.invalid",
        PRIVACY_EXPORT_TOKEN_TTL_MINUTES="31",
    )

    assert any("https://" in error for error in errors)
    assert any("PRIVACY_EXPORT_TOKEN_TTL_MINUTES" in error for error in errors)


def test_runtime_contract_rejects_incomplete_yookassa_test_credentials(monkeypatch):
    errors, _warnings = _run(
        monkeypatch,
        APP_ENV="prod",
        BOT_TOKEN="bot-token",
        ADMIN_IDS="1",
        TELEGRAM_TRANSPORT="polling",
        TELEGRAM_WEBHOOK_ENABLED="0",
        PAYMENT_HTTP_ENABLED="1",
        PAYMENT_PUBLIC_BASE_URL="https://payments.example.invalid",
        PRIVACY_EXPORT_HTTP_ENABLED="1",
        PRIVACY_EXPORT_PUBLIC_BASE_URL="https://privacy.example.invalid",
        PRIVACY_EXPORT_TOKEN_TTL_MINUTES="10",
        YOOKASSA_SHOP_ID="prod-shop",
        YOOKASSA_SECRET_KEY="prod-secret",
        YOOKASSA_TEST_SHOP_ID="test-shop",
        PAYMENT_CHECKOUT_SIGNING_KEY="signing-key",
        METRO_DB_ENGINE="postgres",
        DATABASE_URL="postgresql:///metrotherapy_test",
        LOG_PATH="/tmp/metrotherapy.log",
        HEALTHCHECK_ENABLED="1",
    )

    assert any(
        "YOOKASSA_TEST_SHOP_ID" in error and "configured together" in error
        for error in errors
    )
