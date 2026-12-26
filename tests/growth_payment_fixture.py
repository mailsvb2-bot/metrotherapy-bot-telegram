"""Synthetic transport; exercise canonical YooKassa reconciliation and grants."""
from __future__ import annotations

from contextlib import ExitStack
from decimal import Decimal
from unittest.mock import patch


def fulfill_bound_quote(quote, payment_id, *, completed_at=None, extra_metadata=None):
    from services.payments import reconciliation, verified_reconciliation

    provider = {"id": payment_id, "status": "succeeded", "paid": True,
                "amount": {"value": f"{Decimal(quote.amount_minor).scaleb(-2):.2f}", "currency": quote.currency},
                "metadata": {**(extra_metadata or {}), "quote_version": "1", "intent_id": quote.intent_id,
                             "kind": "tokens", "user_id": str(quote.user_id), "external_user_id": str(quote.user_id),
                             "package_id": quote.package_id, "source": quote.source}}
    with ExitStack() as stack:
        stack.enter_context(patch.object(verified_reconciliation, "verify_yookassa_webhook_with_provider", return_value=provider))
        if completed_at is not None:
            stack.enter_context(patch.object(reconciliation, "_utc_now_iso", return_value=completed_at.isoformat()))
        result = verified_reconciliation.record_verified_yookassa_webhook({"event": "payment.succeeded", "object": provider})
    assert result.ok and result.side_effects_done and result.processing_status == "side_effects_done"
    return result
