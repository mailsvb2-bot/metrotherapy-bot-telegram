from __future__ import annotations

import os
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from services.db import core, db
from services.engine_state import assert_payment_runtime_compatible, payment_runtime_floor_required
from services.payments import telegram_stars as stars, telegram_stars_refunds as refunds
from services.practice_package_prices import telegram_stars_price
from services.premium_entitlements import claim_premium_delivery, pending_delivery, mark_delivery_failed

ROOT = Path(__file__).resolve().parents[1]
PAYER = 75601
CHARGE = "synthetic-payment-runtime-floor"


def _target(tmp_path: Path, generation: int = 0) -> Path:
    target = tmp_path / f"target-{generation}"
    (target / "services").mkdir(parents=True)
    (target / "services/engine_state.py").write_text(
        f"PAYMENT_RUNTIME_GENERATION = {generation}\n" if generation else "# legacy runtime\n",
        encoding="utf-8",
    )
    (target / ".venv/bin").mkdir(parents=True)
    (target / ".venv/bin/python").symlink_to(sys.executable)
    return target


def _pay(package="practice_start_7"):
    payload = stars.build_stars_payload(buyer_user_id=PAYER, package_id=package)
    return stars.record_successful_stars_payment(
        user_id=PAYER, payload=payload, total_amount=telegram_stars_price(package),
        currency="XTR", telegram_charge_id=CHARGE,
    )


def _floor():
    with db() as conn:
        return payment_runtime_floor_required(conn)


def test_old_release_remains_compatible_before_exposure_but_active_recovery_never_drops_generation(tmp_path):
    old, new = _target(tmp_path), _target(tmp_path, 2)
    assert not _floor()
    assert_payment_runtime_compatible(old)
    assert _pay().completed and not _floor() # ordinary bound receipt retains safe pre-exposure rollback
    assert_payment_runtime_compatible(old)
    assert_payment_runtime_compatible(new)
    current_source = (ROOT / "services/engine_state.py").read_text(encoding="utf-8")
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old, recovery_source=current_source)
    assert_payment_runtime_compatible(new, recovery_source=current_source)


def test_unbound_raw_fact_activates_floor_and_old_runtime_is_denied(tmp_path):
    old,new = _target(tmp_path),_target(tmp_path,2)
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
        stars.record_successful_stars_payment(user_id=PAYER,payload="unknown",total_amount=1900,currency="XTR",telegram_charge_id=CHARGE)
    assert _floor()
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    assert_payment_runtime_compatible(new)
    # Row-state fallback covers a pre-marker reader snapshot without weakening
    # the monotonic marker in real operation.
    with db() as conn:
        conn.execute("DELETE FROM engine_state WHERE key='payment_runtime_floor_v2'")
    assert _floor()
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)


def test_legacy_refund_attempt_activates_permanent_floor_through_completion(tmp_path):
    old,new = _target(tmp_path),_target(tmp_path,2)
    assert _pay().completed and not _floor()
    prepared=refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    assert not _floor()
    refunds.claim_stars_refund_attempt(CHARGE,attempt=prepared.attempt)
    refunds.mark_stars_refund_provider_unknown(CHARGE,attempt=prepared.attempt,error="synthetic_lost_ack")
    assert _floor() and refunds.preview_stars_refund(CHARGE).status=="provider_unknown"
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    refunds.mark_stars_refund_provider_succeeded(CHARGE,attempt=prepared.attempt)
    assert refunds.complete_stars_refund(CHARGE).status=="completed"
    assert _floor()
    assert_payment_runtime_compatible(new)
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)


def test_premium_claim_activates_floor_even_if_released_before_external_call(tmp_path):
    old,new = _target(tmp_path),_target(tmp_path,2)
    assert _pay("practice_antistress_60").completed and not _floor()
    item=pending_delivery(user_id=PAYER)[0]
    claimed=claim_premium_delivery(item["id"])
    assert claimed and _floor()
    assert mark_delivery_failed(item["id"],"synthetic_preflight",claim_token=claimed["claim_token"],external_attempted=False)
    assert _floor() and pending_delivery(user_id=PAYER)
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    assert_payment_runtime_compatible(new)


def test_unreadable_or_invalid_floor_fails_closed(tmp_path):
    old=_target(tmp_path)
    with db() as conn:
        conn.execute("INSERT INTO engine_state(key,value) VALUES('payment_runtime_floor_v2','corrupt')")
    with pytest.raises(RuntimeError, match="payment_runtime_floor_marker_invalid"):
        assert_payment_runtime_compatible(old)
    with sqlite3.connect(":memory:") as conn:
        with pytest.raises(sqlite3.Error):
            payment_runtime_floor_required(conn)


@pytest.mark.skipif(os.name != "posix", reason="requires canonical POSIX shell compatibility owner")
def test_real_floor_only_checker_allows_old_before_exposure_and_denies_after(tmp_path):
    old,new = _target(tmp_path),_target(tmp_path,2)
    env_file=tmp_path/"synthetic.env"
    env_file.write_text("APP_ENV=test\nLOAD_DOTENV=0\nMETRO_DB_ENGINE=sqlite\nDATABASE_URL=''\nMETRO_DB_PATH="+shlex.quote(str(core.DB_PATH))+"\n", encoding="utf-8")
    env=dict(os.environ,METROTHERAPY_ENV_FILE=str(env_file),METRO_RUNTIME_ROOT=str(tmp_path/"runtime"),
             METRO_WRITABLE_ROOT=str(tmp_path/"state"),PYTHONDONTWRITEBYTECODE="1")
    def check(target):
        return subprocess.run(["bash",str(ROOT/"scripts/check_release_runtime_compatibility.sh"),str(target),"--payment-floor-only"],
                              env=env,capture_output=True,text=True,timeout=30,check=False)
    before=check(old)
    assert before.returncode==0 and "RELEASE_PAYMENT_RUNTIME_FLOOR_OK" in before.stdout, before.stderr
    with pytest.raises(stars.StarsPaymentError):
        stars.record_successful_stars_payment(user_id=PAYER,payload="unknown",total_amount=1900,currency="XTR",telegram_charge_id=CHARGE)
    after=check(old)
    assert after.returncode!=0 and "payment_runtime_floor_incompatible_release" in after.stderr
    compatible=check(new)
    assert compatible.returncode==0 and "RELEASE_PAYMENT_RUNTIME_FLOOR_OK" in compatible.stdout,compatible.stderr


def test_legacy_floor_schema_without_new_columns_is_safe_but_partial_schema_is_not():
    # Reader compatibility before any new schema or provider exposure is
    # deliberately preserved; an unreadable partial old snapshot is not.
    with sqlite3.connect(":memory:") as conn:
        conn.executescript(
            """
            CREATE TABLE engine_state(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE payments(user_id INTEGER,processing_status TEXT);
            CREATE TABLE telegram_stars_refunds(status TEXT);
            CREATE TABLE premium_delivery_outbox(status TEXT);
            """
        )
        assert not payment_runtime_floor_required(conn)
        conn.execute("DROP TABLE premium_delivery_outbox")
        with pytest.raises(RuntimeError, match="payment_runtime_floor_schema_unreadable"):
            payment_runtime_floor_required(conn)


def test_premium_sending_row_recovers_floor_when_marker_is_missing(tmp_path):
    old, new = _target(tmp_path), _target(tmp_path, 2)
    assert _pay("practice_antistress_60").completed
    item = pending_delivery(user_id=PAYER)[0]
    claimed = claim_premium_delivery(item["id"])
    assert claimed and _floor()
    # Model a restored database snapshot lacking the monotonic marker while
    # its actual current owner's provider claim is still outstanding.
    with db() as conn:
        conn.execute("DELETE FROM engine_state WHERE key='payment_runtime_floor_v2'")
    assert _floor()
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    assert_payment_runtime_compatible(new)


def test_corrupt_or_symlink_release_capability_cannot_authorize_old_writer(tmp_path):
    old, new = _target(tmp_path), _target(tmp_path, 2)
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
        stars.record_successful_stars_payment(
            user_id=PAYER, payload="unknown", total_amount=1900,
            currency="XTR", telegram_charge_id=CHARGE,
        )
    source = old / "services/engine_state.py"
    source.write_text("PAYMENT_RUNTIME_GENERATION = 2\nPAYMENT_RUNTIME_GENERATION = 0\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    source.unlink()
    source.symlink_to(new / "services/engine_state.py")
    with pytest.raises(RuntimeError, match="payment_runtime_floor_incompatible_release"):
        assert_payment_runtime_compatible(old)
    assert_payment_runtime_compatible(new)
