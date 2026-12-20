from __future__ import annotations

import os
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.accounts.identity import ensure_account
from services.db import db
from services.db.runtime import CONFIG
from services.payments.reconciliation import ReconciliationResult, record_yookassa_webhook
from services.payments.retry_queue import (
    claim_due_payment_retries,
    enqueue_verified_payment_retry,
)
from services.payments.telegram_stars import (
    build_stars_payload,
    record_successful_stars_payment,
)
from services.payments.telegram_stars_refunds import (
    cancel_prepared_stars_refund,
    prepare_stars_refund,
    preview_stars_refund,
)
from services.payments.yookassa_quotes import (
    QUOTE_VERSION, CheckoutQuote, bind_checkout_payment, reserve_checkout_quote,
)
from services.practice_package_prices import change_price, current_price
from services.practice_token_contract import package_by_id, telegram_stars_price, telegram_stars_pricing_mode
from services.practice_tokens import get_wallet, grant_tokens, grant_tokens_for_payment
from services.schema import init_db


def _enabled(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def _assert_ci_guardrails() -> None:
    if not _enabled("POSTGRES_CI_SMOKE"):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED explicit POSTGRES_CI_SMOKE=1 is required")
    if (os.getenv("APP_ENV") or "").strip().lower() in {"prod", "production"}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refuses production environment")
    if not CONFIG.uses_postgres:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED active engine is not Postgres")


def _exercise_payment_and_refund() -> tuple[int, str]:
    suffix = uuid.uuid4().hex
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    charge_id = f"postgres-ci-stars-{suffix}"
    package_id = "practice_start_7"
    package = package_by_id(package_id)
    payload = build_stars_payload(buyer_user_id=user_id, package_id=package_id)
    amount = telegram_stars_price(package_id)

    first = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency="XTR",
        telegram_charge_id=charge_id,
    )
    duplicate = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency="XTR",
        telegram_charge_id=charge_id,
    )
    if first.duplicate or not duplicate.duplicate:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED Stars idempotency contract")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED token grant contract")

    plan = preview_stars_refund(charge_id)
    if not plan.refundable or plan.tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund preflight contract")
    prepared = prepare_stars_refund(charge_id, requested_by=user_id)
    if prepared.status != "prepared" or get_wallet(user_id).available_tokens != 0:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund hold contract")
    cancel_prepared_stars_refund(charge_id, error="ci_provider_not_called")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund hold rollback contract")
    return user_id, charge_id


def _exercise_concurrent_payment_grant() -> None:
    user_id = 8_500_000_000 + (uuid.uuid4().int % 1_000_000_000)
    payment_id = f"postgres-ci-concurrent-{uuid.uuid4().hex}"
    package_id = "practice_start_7"
    package = package_by_id(package_id)
    ensure_account(user_id)

    def grant_once() -> bool:
        inserted, _wallet, _ledger_id = grant_tokens_for_payment(
            provider="postgres_ci",
            provider_payment_id=payment_id,
            user_id=user_id,
            package_id=package_id,
            source="postgres_concurrency_probe",
        )
        return bool(inserted)

    with ThreadPoolExecutor(max_workers=4) as pool:
        inserted_flags = list(pool.map(lambda _: grant_once(), range(4)))

    if sum(1 for item in inserted_flags if item) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment claim contract")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment wallet contract")
    with db() as conn:
        grant_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM payment_token_grants WHERE provider=? AND provider_payment_id=?",
                ("postgres_ci", payment_id),
            ).fetchone()["n"]
        )
        lot_count = int(
            conn.execute(
                "SELECT COUNT(*) AS n FROM practice_token_lots WHERE provider=? AND provider_payment_id=?",
                ("postgres_ci", payment_id),
            ).fetchone()["n"]
        )
    if grant_count != 1 or lot_count != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent payment provenance contract")


def _exercise_concurrent_distinct_wallet_credits() -> None:
    user_id = 9_500_000_000 + (uuid.uuid4().int % 1_000_000_000)
    suffix = uuid.uuid4().hex
    provider = "postgres_ci"
    payment_id = f"postgres-ci-wallet-payment-{suffix}"
    manual_key = f"postgres-ci-wallet-manual-{suffix}"
    package_id = "practice_start_7"
    paid_tokens = package_by_id(package_id).tokens
    ensure_account(user_id)
    get_wallet(user_id)  # Test concurrent credits to an existing wallet, not first-time creation.
    start = Barrier(3, timeout=15)

    def pay() -> tuple[bool, int | None]:
        start.wait()
        inserted, _, ledger_id = grant_tokens_for_payment(
            user_id=user_id, provider=provider, provider_payment_id=payment_id, package_id=package_id,
        )
        return inserted, ledger_id

    def manual() -> tuple[bool, int | None]:
        start.wait()
        inserted, _, ledger_id = grant_tokens(
            user_id, package_id=package_id, amount=4, idempotency_key=manual_key,
        )
        return inserted, ledger_id

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(manual), pool.submit(pay), pool.submit(pay)]
        (manual_added, manual_id), *payments = [future.result() for future in futures]

    if not manual_added or sum(added for added, _ in payments) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet credit applied count")
    payment_ledger_id = payments[0][1]
    if payment_ledger_id is None or any(ledger_id != payment_ledger_id for _, ledger_id in payments):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet payment replay ledger")
    total = 4 + paid_tokens
    wallet = get_wallet(user_id)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, amount, balance_after FROM practice_ledger WHERE user_id=? ORDER BY id", (wallet.user_id,),
        ).fetchall()
        lots = conn.execute(
            "SELECT granted_tokens FROM practice_token_lots WHERE user_id=?", (wallet.user_id,),
        ).fetchall()
        receipt = conn.execute(
            "SELECT ledger_id, tokens_granted FROM payment_token_grants WHERE provider=? AND provider_payment_id=?",
            (provider, payment_id),
        ).fetchone()
    if wallet.available_tokens != total or sorted(row["granted_tokens"] for row in lots) != sorted((4, paid_tokens)):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet balance and lots")
    if len(rows) != 2 or {row["id"]: row["amount"] for row in rows} != {manual_id: 4, payment_ledger_id: paid_tokens}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet ledger amounts")
    if rows[0]["balance_after"] != rows[0]["amount"] or rows[1]["balance_after"] != total:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet ledger running balance")
    if not receipt or (receipt["ledger_id"], receipt["tokens_granted"]) != (payment_ledger_id, paid_tokens):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED mixed wallet receipt")


def _exercise_payment_retry_claim_concurrency() -> None:
    payment_id = f"postgres-ci-payment-retry-{uuid.uuid4().hex}"
    payload = {
        "event": "payment.succeeded",
        "object": {
            "id": payment_id,
            "status": "succeeded",
            "amount": {"value": "2499.00", "currency": "RUB"},
            "metadata": {
                "project": "metrotherapy",
                "user_id": "885099",
                "source": "max",
                "kind": "tokens",
                "package_id": "practice_start_7",
            },
        },
    }
    result = ReconciliationResult(
        ok=True,
        provider="yookassa",
        provider_payment_id=payment_id,
        status="succeeded",
        event="payment.succeeded",
        inserted=False,
        problem="practice_grant_failed:RuntimeError",
        processing_status="action_required",
        side_effects_done=False,
    )
    enqueue_verified_payment_retry(payload, result)

    def claim_once() -> list[int]:
        return [item.id for item in claim_due_payment_retries(limit=1)]

    with ThreadPoolExecutor(max_workers=4) as pool:
        claimed_groups = list(pool.map(lambda _: claim_once(), range(4)))
    claimed_ids = [item for group in claimed_groups for item in group]
    if len(claimed_ids) != 1 or len(set(claimed_ids)) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment retry SKIP LOCKED contract")

    with db() as conn:
        row = conn.execute(
            "SELECT status,lock_token FROM payment_reconciliation_retry WHERE provider=? AND provider_payment_id=?",
            ("yookassa", payment_id),
        ).fetchone()
        if not row or row["status"] != "processing" or not str(row["lock_token"] or ""):
            raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment retry lease persistence contract")
        conn.execute(
            "DELETE FROM payment_reconciliation_retry WHERE provider=? AND provider_payment_id=?",
            ("yookassa", payment_id),
        )


def _assert_ledgers(charge_id: str) -> None:
    with db() as conn:
        payment = conn.execute(
            "SELECT processing_status FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
        refund = conn.execute(
            "SELECT status, attempts FROM telegram_stars_refunds WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
    if not payment or payment["processing_status"] != "side_effects_done":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED payment ledger contract")
    if not refund or refund["status"] != "failed" or int(refund["attempts"]) != 1:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED refund ledger contract")


def _exercise_yookassa_checkout_quote() -> None:
    suffix = uuid.uuid4().hex
    user_id = 8_000_000_000 + (uuid.uuid4().int % 1_000_000_000)
    package = package_by_id("practice_start_7")
    # Deliberately differs from the old static catalog price.
    quote = CheckoutQuote(suffix, user_id, package.package_id, (package.price_rub + 20) * 100, "RUB", "max", "")
    bar = Barrier(2)

    def reserve(candidate: CheckoutQuote) -> bool:
        bar.wait(timeout=10)
        return reserve_checkout_quote(candidate)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve, quote)
        second = pool.submit(reserve, replace(quote, amount_minor=quote.amount_minor + 100))
        won, other_won = first.result(timeout=15), second.result(timeout=15)
    if won == other_won:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED checkout id reserved with incompatible prices")
    if other_won:
        quote = replace(quote, amount_minor=quote.amount_minor + 100)
    provider_obj = {
        "id": f"postgres-ci-yookassa-{suffix}",
        "status": "succeeded",
        "amount": {"currency": "RUB", "value": f"{quote.amount_minor // 100}.00"},
        "metadata": {
            "quote_version": QUOTE_VERSION, "intent_id": quote.intent_id, "kind": "tokens",
            "user_id": str(user_id), "external_user_id": str(user_id),
            "package_id": quote.package_id, "source": quote.source,
        },
    }
    if not bind_checkout_payment(quote, provider_obj):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED checkout binding")
    event = {"event": "payment.succeeded", "object": provider_obj}
    if not all(record_yookassa_webhook(event).side_effects_done for _ in range(2)):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED quoted payment did not reconcile")
    if get_wallet(user_id).available_tokens != package.tokens:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED quoted payment not credited exactly once")
    print("POSTGRES_CI_YOOKASSA_CHECKOUT_QUOTE_OK")


def _exercise_concurrent_catalog_edit() -> None:
    if telegram_stars_pricing_mode() != "explicit":
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED explicit Stars required for catalog edit scenario")
    sku = "practice_start_7"
    before = current_price(sku)
    gate = Barrier(2)

    def save(offset: int) -> bool:
        gate.wait(timeout=10)
        return change_price(sku, expected=before, rub=before.rub + offset, xtr=before.xtr, changed_by=8_000_000_001)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(save, (17, 18)))
    after = current_price(sku)
    if sum(results) != 1 or after.revision != before.revision + 1 or after.rub not in {before.rub + 17, before.rub + 18}:
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED concurrent catalog edit")
    if not change_price(sku, expected=after, rub=before.rub, xtr=before.xtr, changed_by=8_000_000_001):
        raise SystemExit("POSTGRES_CI_SMOKE_FAILED catalog reset for second CI run")
    print("POSTGRES_CI_CATALOG_COMPARE_AND_SET_OK")


def main() -> int:
    _assert_ci_guardrails()
    init_db()
    _, charge_id = _exercise_payment_and_refund()
    _assert_ledgers(charge_id)
    _exercise_concurrent_payment_grant()
    _exercise_concurrent_distinct_wallet_credits()
    _exercise_payment_retry_claim_concurrency()
    _exercise_yookassa_checkout_quote()
    _exercise_concurrent_catalog_edit()
    print("POSTGRES_CI_SMOKE_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
