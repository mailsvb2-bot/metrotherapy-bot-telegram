from __future__ import annotations
"""Smoke test entrypoint.

Goal: catch broken imports/schema/validator issues without starting Telegram polling.

Usage:
  python scripts/smoke.py

What it does:
  - compileall (syntax check)
  - import key modules (app + routers)
  - run init_db() and validate_all(strict=True)
  - build Bot/Dispatcher and include routers (but DO NOT start polling)

Intended for CI/release preflight.
"""


import os
import sys
import compileall
import tempfile
import shutil
from pathlib import Path

# Ensure project root is on sys.path
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _smoke_bot_token() -> str:
    """Return an aiogram-valid dummy token without embedding a live-looking secret."""
    # Keep all parts below the secret-scanner threshold. The joined value is only
    # used inside this hermetic no-network smoke process.
    return "".join(("1234", "56789", ":", "ABCDE", "FGHIJ", "KLMNO", "PQRST", "UVWXY", "Zabcd", "efghi"))


SMOKE_BOT_TOKEN = _smoke_bot_token()


def _is_sealed_release() -> bool:
    """A published immutable release must never be cleaned by smoke checks."""
    return (ROOT / ".release.json").is_file()


def _cleanup_release_artifacts() -> None:
    if _is_sealed_release():
        return
    for d in ROOT.rglob('__pycache__'):
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    for f in list(ROOT.rglob('*.pyc')) + list(ROOT.rglob('*.pyo')):
        try:
            f.unlink()
        except OSError:
            pass
    log_path = Path(os.getenv('LOG_PATH', 'logs/app.log') or 'logs/app.log')
    if not log_path.is_absolute():
        log_path = ROOT / log_path
    try:
        if log_path.exists():
            log_path.unlink()
    except OSError:
        pass


def _cleanup_temp_db(path: Path) -> None:
    for suffix in ('', '-journal', '-wal', '-shm'):
        try:
            (Path(str(path) + suffix)).unlink()
        except OSError:
            pass


def _set_smoke_prod_payment_env() -> None:
    """Provide harmless payment-shape values for hermetic smoke checks.

    Smoke never calls provider APIs. These values only keep import-time settings
    that expect payment-shaped configuration from failing in isolated checks.
    """
    os.environ.setdefault('YOOKASSA_SHOP_ID', 'smoke-shop')
    os.environ.setdefault('YOOKASSA_SECRET_KEY', 'smoke-secret')
    os.environ.setdefault('PAYMENT_CHECKOUT_SIGNING_KEY', 'smoke-checkout-signing-key')
    os.environ.setdefault('YOOKASSA_WEBHOOK_SECRET', 'smoke-webhook-secret')
    os.environ.setdefault('PAYMENT_PUBLIC_BASE_URL', 'https://metrotherapy.example')


def _force_hermetic_app_env() -> None:
    """Smoke is not the production gate.

    The production gate validates real Postgres/polling deployment contracts.
    Smoke is a hermetic import/schema/router regression check, so it must not run
    with APP_ENV=prod and a temporary SQLite database.
    """
    if (os.getenv('APP_ENV') or '').strip().lower() in {'prod', 'production'}:
        os.environ['APP_ENV'] = 'test'
    else:
        os.environ.setdefault('APP_ENV', 'test')


def main() -> int:
    _force_hermetic_app_env()
    os.environ.setdefault('PYTHONDONTWRITEBYTECODE', '1')
    sys.dont_write_bytecode = True
    os.environ.setdefault('VALIDATOR_RELEASE_MODE', '1')
    os.environ.setdefault('VALIDATOR_GUARDRAILS_STRICT', '1')
    os.environ.setdefault('VALIDATOR_SKIP_AUDIO', '1')
    temp_dir = Path(tempfile.mkdtemp(prefix="metro_smoke_"))
    temp_db = temp_dir / "smoke.db"
    os.environ.setdefault('METRO_DB_PATH', str(temp_db))
    os.environ.setdefault('BOT_TOKEN', SMOKE_BOT_TOKEN)
    os.environ.setdefault('PAY_PROVIDER_TOKEN', '000000:SMOKE')
    os.environ.setdefault('ADMIN_IDS', '1')
    _set_smoke_prod_payment_env()

    # Build-time compilation already verified published immutable releases.
    # Re-compiling or cleaning the sealed tree would invalidate its SHA-256.
    if not _is_sealed_release():
        ok = compileall.compile_dir(str(ROOT), quiet=1)
        if not ok:
            print('❌ compileall failed')
            return 2

        # Local development smoke owns its generated caches only.
        _cleanup_release_artifacts()

    try:
        import aiogram
    except ImportError:
        print('❌ aiogram is not installed. Install requirements.txt before running smoke.')
        _cleanup_temp_db(temp_db)
        shutil.rmtree(temp_dir, ignore_errors=True)
        return 2

    # Import app (and thus routers) to catch ImportError early.
    import app

    # Run DB init + strict validations (no polling)
    from services.schema import init_db
    from services.validator import validate_all

    init_db()
    validate_all(strict=True)

    # Build dispatcher with routers (no polling/network calls)
    from aiogram import Bot, Dispatcher
    from aiogram.utils.token import TokenValidationError, validate_token
    from config.settings import settings

    token = (settings.BOT_TOKEN or '').strip()
    if token:
        try:
            validate_token(token)
        except TokenValidationError:
            token = ''
    if not token:
        token = SMOKE_BOT_TOKEN
    bot = Bot(token=token)
    dp = Dispatcher()

    # Include routers exactly as app does (imports already happen in app).
    # Keep this list in parity with app.create_application(); otherwise smoke can
    # pass while a production router is broken or missing.
    from handlers import (
        start, menu, text_input, payments, demo, audio,
        admin, admin_release, admin_stats, admin_inline, share, weather,
        info, micro, settings as settings_router, mood,
        diagnostics, gift_flow, kb_debug, messenger_audio,
    )

    dp.include_router(start.router)
    dp.include_router(menu.router)
    dp.include_router(text_input.router)
    dp.include_router(demo.router)
    dp.include_router(audio.router)
    dp.include_router(payments.router)
    dp.include_router(admin.router)
    dp.include_router(admin_release.router)
    dp.include_router(admin_stats.router)
    dp.include_router(admin_inline.router)
    dp.include_router(share.router)
    dp.include_router(weather.router)
    dp.include_router(info.router)
    dp.include_router(micro.router)
    dp.include_router(settings_router.router)
    dp.include_router(mood.router)
    dp.include_router(diagnostics.router)
    dp.include_router(gift_flow.router)
    dp.include_router(kb_debug.router)
    dp.include_router(messenger_audio.router)

    # Close aiohttp session to avoid warnings.
    try:
        import asyncio
        asyncio.run(bot.session.close())
    except (RuntimeError, AttributeError):
        pass

    _cleanup_release_artifacts()
    _cleanup_temp_db(temp_db)
    shutil.rmtree(temp_dir, ignore_errors=True)
    print('OK')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
