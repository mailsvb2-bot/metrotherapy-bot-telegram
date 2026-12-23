from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

from services.payments.verified_reconciliation import yookassa_webhook_http_status
from services.payments.reconciliation import record_yookassa_webhook
from services.payments.yookassa_quotes import (
    QUOTE_PENDING,
    CheckoutQuote,
    bind_checkout_payment,
    reserve_checkout_quote,
)


def test_quote_reservation_and_binding_cannot_be_overwritten_by_concurrent_checkouts():
    quote = CheckoutQuote("test-intent", 82774, "practice_start_7", 249900, "RUB", "max", "")
    changed = replace(quote, amount_minor=299900)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve_checkout_quote, (quote, changed)))
    assert results.count(True) == 1
    winner = quote if results[0] else changed
    loser = changed if results[0] else quote
    assert reserve_checkout_quote(winner)
    assert not reserve_checkout_quote(loser)

    obj = {
        "id": "test-provider-id",
        "status": "succeeded",
        "amount": {"currency": "RUB", "value": f"{winner.amount_minor // 100}.00"},
        "metadata": {
            "quote_version": "1", "intent_id": winner.intent_id, "kind": "tokens",
            "user_id": str(winner.user_id), "external_user_id": str(winner.user_id),
            "package_id": winner.package_id, "source": winner.source,
        },
    }
    notification = {"event": "payment.succeeded", "object": obj}
    pending = record_yookassa_webhook(notification)
    assert pending.problem == QUOTE_PENDING
    assert yookassa_webhook_http_status(pending) == (503, True)
    assert not pending.inserted

    other_id = {**obj, "id": "other-provider-id"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda data: bind_checkout_payment(winner, data), (obj, other_id)))
    assert outcomes.count(True) == 1
    bound = obj if outcomes[0] else other_id
    unbound = other_id if outcomes[0] else obj
    assert bind_checkout_payment(winner, bound)
    assert not bind_checkout_payment(winner, unbound)
    assert not bind_checkout_payment(winner, {**bound, "amount": {"currency": "RUB", "value": "1.00"}})
    assert record_yookassa_webhook({**notification, "object": unbound}).problem == "checkout_quote_mismatch"
    assert record_yookassa_webhook({**notification, "object": bound}).side_effects_done
