from __future__ import annotations

import atexit
import os
import sys
import tempfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TEST_ROOT = Path(tempfile.mkdtemp(prefix=f"metrotherapy_pytest_{os.getuid()}_"))
# Concurrent test workers may have identical PIDs in separate container namespaces.
# A unique per-process root keeps their disposable SQLite files disjoint.
atexit.register(shutil.rmtree, TEST_ROOT, ignore_errors=True)

# Pytest must never inherit production DB/messenger/webhook state from systemd/.env.
os.environ["APP_ENV"] = "test"
os.environ["LOAD_DOTENV"] = "0"
os.environ["METRO_DB_ENGINE"] = "sqlite"
os.environ["DATABASE_URL"] = ""
TEST_DB_PATH = TEST_ROOT / f"pytest_{os.getpid()}.db"
for suffix in ("", "-wal", "-shm"):
    (TEST_ROOT / f"{TEST_DB_PATH.name}{suffix}").unlink(missing_ok=True)
os.environ["METRO_DB_PATH"] = str(TEST_DB_PATH)

os.environ.setdefault("BOT_TOKEN", "000000:TEST")
os.environ.setdefault("PAY_PROVIDER_TOKEN", "000000:TEST")
os.environ.setdefault("PUBLIC_BASE_URL", "https" + "://" + "metrotherapy.ru")

# Messenger/webhook defaults for deterministic unit tests.
os.environ["TELEGRAM_TRANSPORT"] = "polling"
os.environ["TELEGRAM_WEBHOOK_ENABLED"] = "0"
os.environ["MESSENGER_WEBHOOK_ENABLED"] = "0"

# Prevent real server integrations leaking into tests.
for name in (
    "MAX_BOT_TOKEN",
    "MAX_BOT_NAME",
    "MAX_BOT_LINK_BASE",
    "VK_GROUP_TOKEN",
    "VK_CONFIRMATION_TOKEN",
    "VK_SECRET",
    "VK_GROUP_ID",
    "MESSENGER_PUBLIC_BASE_URL",
    "TELEGRAM_WEBHOOK_PUBLIC_BASE_URL",
    "TELEGRAM_WEBHOOK_SECRET_TOKEN",
):
    os.environ.pop(name, None)

# Tests that exercise messenger text entrypoints must use the same canonical
# schema bootstrap as application startup. Otherwise a fresh isolated pytest DB
# exists but has no users/events tables, and button-parity tests fail before
# reaching the messenger behavior under test.
from services.schema import init_db

init_db()
SCHEMA_TEMPLATE_PATH = TEST_ROOT / f"pytest_schema_{os.getpid()}.db"
shutil.copy2(TEST_DB_PATH, SCHEMA_TEMPLATE_PATH)

import pytest


@pytest.fixture(autouse=True)
def _isolated_default_database(monkeypatch):
    """Give every test a fresh canonical database snapshot.

    Application services open independent connections, so transaction rollback
    cannot isolate them. Copying a schema-only SQLite snapshot is both honest
    and fast: state can never leak between tests, while migrations are not rerun
    hundreds of times.
    """

    for suffix in ("", "-wal", "-shm"):
        Path(f"{TEST_DB_PATH}{suffix}").unlink(missing_ok=True)
    from services.db import core as db_core

    # Some integration tests reload DB configuration for a separate file.
    # Copying the snapshot is insufficient if the next test still targets that file.
    monkeypatch.setattr(db_core, "DB_PATH", TEST_DB_PATH)
    shutil.copy2(SCHEMA_TEMPLATE_PATH, TEST_DB_PATH)
    yield


@pytest.fixture
def isolated_job_db(tmp_path, monkeypatch):
    """Keep the real queue and asynchronous writer on one fresh SQLite file.

    Other legacy tests reload db.core and may leave its module-level path
    pointing at a different test DB. These end-to-end proofs must not drain it.
    """
    from services.db import core
    from services import db_writer
    target = tmp_path / "isolated-jobs.db"
    shutil.copy2(SCHEMA_TEMPLATE_PATH, target)
    monkeypatch.setattr(core, "DB_PATH", target)
    monkeypatch.setattr(db_writer, "DB_PATH", target)
    return target


@pytest.fixture(autouse=True)
def _phase2_stars_invoice_transport_bridge(request, monkeypatch):
    """Keep the focused phase-2 test aligned with the installed transport owner.

    ``telegram_stars.send_stars_invoice`` is intentionally replaced at startup by
    ``stars_invoice_transport.send_stars_invoice``. The focused test changes the
    public module's package/flag doubles between assertions; this bridge forwards
    only those doubles to the actual owner and is inactive for every other module.
    """

    if Path(str(request.fspath)).name != "test_telegram_stars_critical_paths_phase2.py":
        yield
        return

    from services.payments import stars_invoice_transport as transport
    from services.payments import telegram_stars as stars

    monkeypatch.setattr(transport, "package_by_id", lambda package_id: stars.package_by_id(package_id))
    monkeypatch.setattr(transport, "telegram_stars_enabled", lambda: stars.telegram_stars_enabled())
    monkeypatch.setattr(
        transport,
        "create_gift_checkout_token",
        lambda **kwargs: stars.create_gift_checkout_token(**kwargs),
    )
    monkeypatch.setattr(transport, "log_event", lambda *args, **kwargs: stars.log_event(*args, **kwargs))
    yield


@pytest.fixture
def verified_ad_policy(monkeypatch):
    """Explicit synthetic compliance scope for tests using fake provider I/O.

    Never inherited by unrelated tests or by application environments.
    """
    import json
    from datetime import date, timedelta

    today = date.today()
    records = [dict(provider='yandex_direct', placement=placement, account='test-agency',
                    advertiser_country='RU', target_country='RU', policy_verified=True,
                    verified_on=today.isoformat(), valid_until=(today + timedelta(days=1)).isoformat(),
                    evidence_reference='test-only simulated legal and territory review', territory_scope_verified=True,
                    allowed_region_ids=[1, 2, 47, 225]) for placement in ('yandex_search','yandex_network')]
    monkeypatch.setenv('GROWTH_AD_COMPLIANCE_POLICY_JSON', json.dumps(records))
    monkeypatch.setenv('GROWTH_VISUAL_AD_PROVIDER', 'yandex_direct')
    monkeypatch.setenv('GROWTH_VISUAL_AD_PLACEMENT', 'yandex_search')
    monkeypatch.setenv('GROWTH_VISUAL_AD_ACCOUNT', 'test-agency')
    monkeypatch.setenv('GROWTH_VISUAL_AD_TARGET_COUNTRY', 'RU')
    return records
