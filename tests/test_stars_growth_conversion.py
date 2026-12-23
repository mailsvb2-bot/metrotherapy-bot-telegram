from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager

import pytest

from services import growth_conversion_hub as hub
from services.db import db
from services.gift_claims import create_gift_checkout_token
from services.payments import telegram_stars as stars
from services.payments.telegram_stars_refunds import (
    complete_stars_refund,
    mark_stars_refund_provider_succeeded,
    prepare_stars_refund,
)
from services.practice_package_prices import telegram_stars_price
from services.practice_tokens import get_wallet


def _payment(*, user_id=788001, charge_id="private-provider-charge", gift_token=""):
    package = "practice_start_7"
    return dict(
        user_id=user_id,
        payload=stars.build_stars_payload(buyer_user_id=user_id, package_id=package, gift_token=gift_token),
        total_amount=telegram_stars_price(package),
        currency="XTR",
        telegram_charge_id=charge_id,
    )


def _rows():
    with db() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM growth_conversion_outbox WHERE source_platform='telegram_stars' ORDER BY id"
        ).fetchall()]


def test_fulfilled_stars_and_gifts_are_counted_once_and_keep_provider_units():
    payment = _payment()
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    assert get_wallet(payment["user_id"]).available_tokens == 7

    buyer_id = 788002
    token = create_gift_checkout_token(
        buyer_user_id=buyer_id, package_id="practice_start_7", source_platform="telegram"
    )
    gift = _payment(user_id=buyer_id, charge_id="private-gift-charge", gift_token=token)
    assert stars.record_successful_stars_payment(**gift).gift_token == token
    assert stars.record_successful_stars_payment(**gift).duplicate
    assert get_wallet(buyer_id).available_tokens == 0

    rows = _rows()
    assert [row["conversion_type"] for row in rows] == ["payment_success", "gift_paid"]
    for row, event in zip(rows, (payment, gift), strict=True):
        assert row["currency"] == "XTR"
        assert row["amount_minor"] == event["total_amount"]
        assert row["external_event_id"] == "xtr:" + hashlib.sha256(
            event["telegram_charge_id"].encode()
        ).hexdigest()
        assert row["dispatch_allowed"] == 0 and row["target_provider"] == "none"
        assert row["attribution_json"] == "{}"
        assert event["telegram_charge_id"] not in str(row)
        assert event["payload"] not in str(row)
        assert token not in str(row)
    assert json.loads(rows[1]["payload_json"])["gift_token_present"] is True

    hub.record_payment_conversion_dry_run_safe(
        source_platform="yookassa", source_event="payment.succeeded", external_event_id="synthetic-rub",
        user_id=788003, amount_minor=190000, currency="RUB",
    )
    snapshot = hub.conversion_hub_snapshot("all")
    assert snapshot["counts"] == {"payment_success": 2, "gift_paid": 1}
    assert snapshot["payment_counts_by_provider"] == {
        "telegram_stars": {"payment_success": 1, "gift_paid": 1},
        "yookassa": {"payment_success": 1},
    }
    report = hub.build_conversion_hub_report("all")
    assert "Telegram Stars: 1 / 1" in report
    assert "YooKassa: 1 / 0" in report
    assert "не выручка после возвратов" in report
    assert token not in report and payment["telegram_charge_id"] not in report


def test_failed_optional_conversion_is_recovered_by_payment_replay(monkeypatch):
    payment = _payment()

    @contextmanager
    def unavailable():
        raise OSError("synthetic analytics outage")
        yield  # pragma: no cover

    with monkeypatch.context() as patch:
        patch.setattr(hub, "db", unavailable)
        assert stars.record_successful_stars_payment(**payment).completed
    assert _rows() == []
    assert get_wallet(payment["user_id"]).available_tokens == 7

    assert stars.record_successful_stars_payment(**payment).duplicate
    assert stars.record_successful_stars_payment(**payment).duplicate
    assert len(_rows()) == 1
    assert get_wallet(payment["user_id"]).available_tokens == 7


def test_unfulfilled_refund_is_not_a_paid_conversion_and_completed_refund_is_historical(monkeypatch):
    payment = _payment()
    with monkeypatch.context() as patch:
        def fail_grant(**kwargs):
            raise RuntimeError("synthetic grant failure")
        patch.setattr(stars, "grant_tokens_for_payment", fail_grant)
        with pytest.raises(stars.StarsPaymentError, match="processing_failed"):
            stars.record_successful_stars_payment(**payment)
    assert _rows() == []
    prepare_stars_refund(payment["telegram_charge_id"], requested_by=900001)
    mark_stars_refund_provider_succeeded(payment["telegram_charge_id"])
    complete_stars_refund(payment["telegram_charge_id"])
    assert stars.record_successful_stars_payment(**payment).refund_status == "completed"
    assert _rows() == []

    fulfilled = _payment(charge_id="fulfilled-then-refunded")
    assert stars.record_successful_stars_payment(**fulfilled).completed
    prepare_stars_refund(fulfilled["telegram_charge_id"], requested_by=900001)
    mark_stars_refund_provider_succeeded(fulfilled["telegram_charge_id"])
    complete_stars_refund(fulfilled["telegram_charge_id"])
    assert stars.record_successful_stars_payment(**fulfilled).refund_status == "completed"
    assert len(_rows()) == 1  # one historical fulfilled purchase, not net sales
    assert get_wallet(fulfilled["user_id"]).available_tokens == 0
