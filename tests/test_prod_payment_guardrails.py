from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _dummy_bot_token() -> str:
    """Return an aiogram-shaped token without storing a token-shaped literal."""
    return "".join(("1234", "56789", ":", "ABCDE", "FGHIJ", "KLMNO", "PQRST", "UVWXY", "Zabcd", "efghi"))


def _base_prod_env() -> dict[str, str]:
    env = {
        "APP_ENV": "prod",
        "LOAD_DOTENV": "0",
        "PYTHONPATH": str(ROOT),
        "BOT_TOKEN": _dummy_bot_token(),
        "ADMIN_IDS": "1",
        "YOOKASSA_SHOP_ID": "shop",
        "YOOKASSA_SECRET_KEY": "shop-key",
        "PAYMENT_CHECKOUT_SIGNING_KEY": "checkout-key",
        "YOOKASSA_WEBHOOK_SECRET": "webhook-key",
        "YOOKASSA_RECEIPT_EMAIL": "billing@example.com",
        "PAYMENT_PUBLIC_BASE_URL": "https://metrotherapy.example",
        "TOKEN_ECONOMY_ENABLED": "1",
        "TOKEN_ENFORCEMENT_MODE": "hard",
        "TELEGRAM_TRANSPORT": "polling",
        "TELEGRAM_WEBHOOK_ENABLED": "0",
        "TELEGRAM_LEGACY_TOKEN_WEBHOOK_ENABLED": "0",
        "ALLOW_INSECURE_TELEGRAM_WEBHOOK": "0",
        "MESSENGER_WEBHOOK_ENABLED": "0",
        # Prod settings tests must satisfy the canonical production storage
        # contract first, otherwise the early prod contract correctly fails
        # before payment-specific assertions are reached.
        "METRO_DB_ENGINE": "postgres",
        "DATABASE_URL": "postgresql:///metrotherapy_test",
    }
    merged = {**os.environ, **env}
    merged.pop("YOOKASSA_TEST_SHOP_ID", None)
    merged.pop("YOOKASSA_TEST_SECRET_KEY", None)
    return merged


def _import_settings(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", "import config.settings; print('ok')"],
        cwd=str(ROOT),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def test_prod_settings_do_not_require_legacy_telegram_payment_token():
    env = _base_prod_env()
    env.pop("PAY_PROVIDER_TOKEN", None)

    proc = _import_settings(env)

    assert proc.returncode == 0, proc.stderr
    assert "ok" in proc.stdout


def test_prod_settings_reject_dangerous_payment_override_without_drill_flag():
    env = _base_prod_env()
    env["ALLOW_UNVERIFIED_YOOKASSA_WEBHOOK_IN_PROD"] = "1"
    env.pop("PAYMENT_DANGEROUS_OVERRIDES_ALLOWED", None)

    proc = _import_settings(env)

    assert proc.returncode != 0
    assert "Dangerous payment override" in (proc.stderr + proc.stdout)
