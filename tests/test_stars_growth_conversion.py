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
    claim_stars_refund_attempt,
    mark_stars_refund_provider_succeeded,
    prepare_stars_refund,
    preview_stars_refund,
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
    money = snapshot["canonical_fulfilled"]["providers"]
    assert money["telegram_stars"]["products"] == money["telegram_stars"]["gifts"] == 1
    assert money["yookassa"]["products"] == money["yookassa"]["gifts"] == 0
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
    provider_claim = claim_stars_refund_attempt(payment["telegram_charge_id"], attempt=preview_stars_refund(payment["telegram_charge_id"]).attempt)
    mark_stars_refund_provider_succeeded(payment["telegram_charge_id"], attempt=provider_claim.attempt)
    complete_stars_refund(payment["telegram_charge_id"])
    assert stars.record_successful_stars_payment(**payment).refund_status == "completed"
    assert _rows() == []

    fulfilled = _payment(charge_id="fulfilled-then-refunded")
    assert stars.record_successful_stars_payment(**fulfilled).completed
    prepare_stars_refund(fulfilled["telegram_charge_id"], requested_by=900001)
    provider_claim = claim_stars_refund_attempt(fulfilled["telegram_charge_id"], attempt=preview_stars_refund(fulfilled["telegram_charge_id"]).attempt)
    mark_stars_refund_provider_succeeded(fulfilled["telegram_charge_id"], attempt=provider_claim.attempt)
    complete_stars_refund(fulfilled["telegram_charge_id"])
    assert stars.record_successful_stars_payment(**fulfilled).refund_status == "completed"
    assert len(_rows()) == 1  # one historical fulfilled purchase, not net sales
    assert get_wallet(fulfilled["user_id"]).available_tokens == 0


@pytest.mark.asyncio
async def test_consented_native_stars_invoice_preserves_its_campaign_through_payment_and_admin(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from handlers import admin_inline, admin_inline_common, payments
    from services import growth_click_tracking as growth
    from services.admin_ad_links import create_ad_link
    from services.admin_permissions import set_perm
    from services.growth_autopilot import build_growth_autopilot_snapshot
    from services.payments.stars_invoice_transport import send_stars_invoice
    from services.roles import ROLE_MARKETING, ROLE_SUPPORT, grant_role

    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    buyer = 788041
    from services.messenger.entrypoints import register_user_entry
    assert register_user_entry(buyer, platform="telegram", external_user_id=str(buyer)).user_id == buyer
    first = create_ad_link("telegram_ads", campaign="stars-first", creative="one")
    second = create_ad_link("telegram_ads", campaign="stars-second", creative="two")
    ticket = growth.issue_measurement_ticket(first["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=ticket)
    invoices = []

    class Bot:
        async def create_invoice_link(self, **kwargs):
            payload = kwargs["payload"]
            order = stars.parse_stars_payload(payload)
            # Proof exists before the provider may expose the invoice to the buyer.
            with db() as conn:
                assert conn.execute(
                    "SELECT COUNT(*) FROM events WHERE user_id=? AND correlation_id=?",
                    (buyer, "stars-invoice:" + order.invoice_reference),
                ).fetchone()[0] == 1
            invoices.append(payload)
            return "https://t.me/$synthetic-stars"

    message = SimpleNamespace(from_user=SimpleNamespace(id=buyer, is_bot=False),
                              chat=SimpleNamespace(id=buyer, type="private"),
                              bot=Bot(), answer=AsyncMock())
    await send_stars_invoice(message, package_id="practice_start_7")

    other_ticket = growth.issue_measurement_ticket(second["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=other_ticket)
    await send_stars_invoice(message, package_id="practice_start_7")
    assert invoices[0] != invoices[1]
    assert all(len(invoice.encode()) <= 128 and invoice.startswith("xtr:v2:") for invoice in invoices)

    amount = telegram_stars_price("practice_start_7")
    precheckout = SimpleNamespace(
        from_user=message.from_user, invoice_payload=invoices[0], currency="XTR",
        total_amount=amount, answer=AsyncMock(),
    )
    await payments._pre_checkout(precheckout)
    precheckout.answer.assert_awaited_once_with(ok=True, error_message=None)
    precheckout.from_user = SimpleNamespace(id=buyer+1,is_bot=False)
    await payments._pre_checkout(precheckout)
    assert precheckout.answer.call_args.kwargs["ok"] is False
    paid = SimpleNamespace(
        from_user=message.from_user, chat=SimpleNamespace(id=buyer,type="private"), answer=AsyncMock(),
        successful_payment=SimpleNamespace(
            invoice_payload=invoices[0], currency="XTR", total_amount=amount,
            telegram_payment_charge_id="synthetic-xtr-first", provider_payment_charge_id="",
        ),
    )
    # Feature rollback stops only new v2 invoices, not settlement of existing ones.
    monkeypatch.delenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED")
    await payments._successful_payment(paid)
    await payments._successful_payment(paid)
    assert "Повторного начисления не было" in paid.answer.call_args.args[0]
    assert get_wallet(buyer).available_tokens == 7
    row, = _rows()
    assert json.loads(row["attribution_json"])["campaign"] == "stars-first"
    assert row["measurement_scope"] == "first_party_link_v2"
    assert row["dispatch_allowed"] == 0
    assert row["target_provider"] == "none"
    fields = ("synthetic-xtr-first", *invoices, ticket, other_ticket, row["measurement_receipt"])
    assert all(value not in row["attribution_json"] and value not in row["payload_json"] for value in fields)
    assert json.loads(row["payload_json"])["purchase_kind"] == "first_purchase"
    snapshot = build_growth_autopilot_snapshot("all")
    xtr = snapshot["payments"]["commercial_economics"]["currencies"]["XTR"]
    assert xtr["gross_captured_minor"] == amount and xtr["purchase_kinds"]["first_purchase"] == 1
    assert xtr["profit_minor"] is None and xtr["cac_minor"] is None
    by_campaign = {r["campaign"]: r for r in snapshot["verified_acquisition"]["items"]}
    assert by_campaign["stars-first"]["paid"] == 1
    assert (by_campaign["stars-first"]["paid_yookassa"], by_campaign["stars-first"]["paid_stars"]) == (0, 1)
    assert by_campaign["stars-second"]["paid"] == 0

    # Replay an old callback after permission revocation and test a different role.
    owner = 788010
    support = 788011
    grant_role(owner, ROLE_MARKETING)
    grant_role(support, ROLE_SUPPORT)
    permission = "admin:growth:autopilot"
    set_perm(owner, permission, True)
    admin_message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock(), chat=SimpleNamespace(type="private", id=owner))
    monkeypatch.setattr(admin_inline_common, "_callback_message", lambda cb: admin_message)
    callback = SimpleNamespace(
        data=permission + ":conversions:all",
        message=admin_message, from_user=SimpleNamespace(id=owner), answer=AsyncMock(),
    )
    state = SimpleNamespace(get_state=AsyncMock(return_value=None), get_data=AsyncMock(return_value={}))
    await admin_inline.admin_gate(callback, state)
    report = admin_message.edit_text.call_args.args[0]
    assert "Telegram Stars: 1 / 0" in report and "покупки 1" in report
    assert all(value not in report for value in fields)
    admin_message.edit_text.reset_mock()
    set_perm(owner, permission, False)
    await admin_inline.admin_gate(callback, state)
    admin_message.edit_text.assert_not_awaited()
    callback.from_user.id = support
    admin_message.chat.id = support
    await admin_inline.admin_gate(callback, state)
    admin_message.edit_text.assert_not_awaited()


@pytest.mark.asyncio
async def test_stars_invoice_without_current_consent_or_with_forged_receipt_stays_unattributed(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from services import growth_click_tracking as growth
    from services.admin_ad_links import create_ad_link
    from services.payments.stars_invoice_transport import send_stars_invoice

    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    buyer = 788042
    from services.messenger.entrypoints import register_user_entry
    assert register_user_entry(buyer, platform="telegram", external_user_id=str(buyer)).user_id == buyer
    link = create_ad_link("telegram_ads", campaign="unmeasured-purchase", creative="two")
    token = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=token)
    # A new organic/declined entry supersedes the older consent.
    assert growth.record_measured_start_safe(buyer, platform="telegram", payload="acq_none")
    payloads = []

    class Bot:
        async def create_invoice_link(self, **kwargs):
            payloads.append(kwargs["payload"])
            return "https://t.me/$synthetic-stars-gift"

    message = SimpleNamespace(from_user=SimpleNamespace(id=buyer, is_bot=False),
                              chat=SimpleNamespace(id=buyer, type="private"),
                              bot=Bot(), answer=AsyncMock())
    gift_token = await send_stars_invoice(message, package_id="practice_start_7", as_gift=True)
    order = stars.parse_stars_payload(payloads[0])
    assert order.gift_token == gift_token and order.invoice_reference
    assert len(payloads[0].encode()) <= 128
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='stars_invoice_measurement'", (buyer,)).fetchone()[0] == 0
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    payment = dict(user_id=buyer, payload=payloads[0], total_amount=order.amount_xtr,
                   currency="XTR", telegram_charge_id="synthetic-xtr-gift")
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    row, = _rows()
    assert row["measurement_scope"] == "" and row["attribution_json"] == "{}"
    assert gift_token not in str(row)
    with db() as conn:
        meta, receipt = conn.execute(
            "SELECT meta,correlation_id FROM events WHERE user_id=? AND name='funnel_start_command' "
            "AND correlation_id LIKE 'growth-measurement:%' ORDER BY id DESC LIMIT 1", (buyer,),
        ).fetchone()
    forged = hub.enqueue_conversion_dry_run(
        conversion_type="payment_success", source_platform="telegram_stars",
        source_event="payment.succeeded", external_event_id="synthetic-forged", user_id=buyer,
        attribution={**json.loads(meta), "measurement_receipt": receipt},
    )
    assert forged.inserted
    assert _rows()[-1]["measurement_scope"] == ""


def test_v2_stars_invoice_contract_fits_every_public_package_and_default_is_backward_compatible(monkeypatch):
    from services.practice_token_contract import DEFAULT_PRACTICE_PACKAGES

    monkeypatch.delenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", raising=False)
    assert not stars.stars_invoice_measurement_enabled()
    for package in DEFAULT_PRACTICE_PACKAGES:
        for gift_token in ("", "gift_" + "a" * 32):
            kwargs = dict(buyer_user_id=2**63-1, package_id=package.package_id, gift_token=gift_token)
            legacy = stars.build_stars_payload(**kwargs)
            v2 = stars.build_stars_payload(**kwargs, unique_invoice=True)
            assert len(v2.encode()) <= 128
            original, updated = stars.parse_stars_payload(legacy), stars.parse_stars_payload(v2)
            assert (original.buyer_user_id, original.package_id, original.amount_xtr, original.gift_token) == (
                updated.buyer_user_id, updated.package_id, updated.amount_xtr, updated.gift_token,
            )
            assert not original.invoice_reference and updated.invoice_reference
            assert stars.parse_stars_payload(stars.build_stars_payload(**kwargs, unique_invoice=True)).invoice_reference != updated.invoice_reference
    with pytest.raises(ValueError, match="payload_invalid"):
        stars.parse_stars_payload("xtr:v2:p:123:practice_start_7:1500:invalid")


@pytest.mark.parametrize("failure", ["storage", "invalid_evidence", "duplicate", "erased", "other_channel", "relinked", "withdrawn", "withdrawn_command"])
def test_stars_invoice_ambiguous_measurement_never_blocks_or_misattributes_payment(monkeypatch, failure):
    from services import growth_click_tracking as growth
    from services.admin_ad_links import create_ad_link

    buyer = 788045
    from services.messenger.entrypoints import register_user_entry
    assert register_user_entry(buyer, platform="telegram", external_user_id=str(buyer)).user_id == buyer
    source = "vk" if failure == "other_channel" else "telegram"
    link = create_ad_link("telegram_ads", campaign="stars-proof-check", creative="one")
    assert growth.redeem_measurement_ticket(buyer, platform=source, token=growth.issue_measurement_ticket(link["payload"], platform=source))
    payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    if failure == "storage":
        @contextmanager
        def unavailable():
            raise OSError("synthetic analytics unavailable")
            yield  # pragma: no cover

        with monkeypatch.context() as patch:
            patch.setattr(hub, "db", unavailable)
            stars.reserve_invoice_measurement(order)
    elif failure == "invalid_evidence":
        def invalid(*args, **kwargs):
            raise RuntimeError("synthetic event evidence rejection")
        with monkeypatch.context() as patch:
            patch.setattr(hub, "log_runtime_event", invalid)
            stars.reserve_invoice_measurement(order)
    else:
        stars.reserve_invoice_measurement(order)
    if failure == "duplicate":
        stars.reserve_invoice_measurement(order)
    if failure in {"withdrawn", "withdrawn_command"}:
        if failure == "withdrawn":
            assert growth.record_measured_start_safe(buyer, platform="telegram", payload="acq_none")
        else:
            growth.withdraw_local_measurement(buyer, platform="max")
        assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    if failure == "relinked":
        from services.accounts.identity import link_channel_to_account
        link_channel_to_account(buyer+1, "telegram", str(buyer), replace_existing=True)
    if failure == "erased":
        with db() as conn:
            conn.execute("DELETE FROM events WHERE user_id=? AND name='funnel_start_command'", (buyer,))
    purchase = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                    currency="XTR", telegram_charge_id="synthetic-fail-closed")
    assert stars.record_successful_stars_payment(**purchase).completed
    assert stars.record_successful_stars_payment(**purchase).duplicate
    assert get_wallet(buyer).available_tokens == 7
    row, = _rows()
    assert row["measurement_scope"] == "" and row["attribution_json"] == "{}" and row["dispatch_allowed"] == 0


def test_linked_payment_canonical_receipt_never_reads_marketing_reservation(monkeypatch):
    from datetime import datetime, timezone

    from test_stars_linked_v3_admission_and_recovery import CANON, CHARGE, RAW, _link, _pay

    _link()
    assert _pay().completed
    assert get_wallet(CANON).available_tokens == 7
    assert get_wallet(RAW).available_tokens == 0
    assert _rows() == []

    # A stale or corrupted first-party projection cannot reinterpret the
    # fulfilled, canonical linked receipt as an advertising consent fact.
    projection = {
        "source_platform": "telegram_stars",
        "source_event": "succeeded",
        "user_id": CANON,
        "external_event_id": "xtr:" + hashlib.sha256(CHARGE.encode()).hexdigest(),
        "conversion_type": "payment_success",
        "amount_minor": telegram_stars_price("practice_start_7"),
        "currency": "XTR",
        "measurement_receipt": "synthetic-stale-receipt",
        "attribution_json": "{}",
    }

    def forbidden(*_args, **_kwargs):
        pytest.fail("linked receipt must not enter the marketing reservation owner")

    monkeypatch.setattr(hub, "_stars_invoice_attribution", forbidden)
    with db() as conn:
        money = []
        assert hub.verified_payment_projection(
            conn, projection, as_of=datetime.now(timezone.utc), money=money,
        ) == (False, None)
        assert money == []
