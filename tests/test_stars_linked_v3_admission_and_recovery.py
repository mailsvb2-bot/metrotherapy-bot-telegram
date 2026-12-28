from __future__ import annotations

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

import pytest

from services.accounts.identity import ensure_account, link_channel_to_account
from services.db import db
from services.gift_claims import claim_gift_token, create_gift_checkout_token
from services.payments import reconciliation, telegram_stars as stars, telegram_stars_refunds as refunds, yookassa_refunds
from services.practice_package_prices import telegram_stars_price
from services.practice_tokens import get_wallet
from services.premium_delivery import MemorySender, flush_premium_delivery_outbox
from services.premium_entitlements import (
    claim_premium_delivery, mark_delivery_failed, mark_delivery_sent, pending_delivery, premium_delivery_claim_current,
)
from services.privacy_controls import export_user_data_snapshot

RAW = 74301
CANON = (1 << 62) + 74301
OTHER = (1 << 62) + 74302
CHARGE = "linked-stars-synthetic"


def _b36(value):
    out = ""
    while value:
        value, remainder = divmod(value,36)
        out = "0123456789abcdefghijklmnopqrstuvwxyz"[remainder] + out
    return out


def _payload(payer=RAW, owner=CANON, package="practice_start_7", gift=""):
    fields = ["xtr","v3","g" if gift else "p",_b36(payer),_b36(owner),package,str(telegram_stars_price(package))]
    if gift:
        fields.append(gift)
    return ":".join([*fields,"a"*24])


def _link(owner=CANON, *, verified=True):
    ensure_account(RAW)  # unrelated low numeric owner must not receive the purchase
    link_channel_to_account(owner,"telegram",str(RAW),verified=verified,replace_existing=True)
    link_channel_to_account(owner,"max",str(84301 if owner == CANON else 84302),verified=verified)


def _pay(payload=None, *, charge=CHARGE, package="practice_start_7", payer=RAW):
    return stars.record_successful_stars_payment(
        user_id=payer,payload=payload or _payload(package=package),total_amount=telegram_stars_price(package),
        currency="XTR",telegram_charge_id=charge,provider_charge_id=charge+"-provider",
    )


def _receipt(charge=CHARGE):
    with db() as conn:
        return dict(conn.execute("SELECT * FROM payments WHERE telegram_charge_id=?", (charge,)).fetchone())


def test_linked_reader_admits_current_exact_account_not_raw_wallet_and_never_issues_v3():
    _link()
    payload = _payload()
    assert stars.validate_stars_pre_checkout(payload=payload,user_id=RAW,currency="XTR",
                                             total_amount=telegram_stars_price("practice_start_7"))
    assert not stars.build_stars_payload(buyer_user_id=RAW,package_id="practice_start_7").startswith("xtr:v3:")
    assert _pay(payload).completed
    receipt = _receipt()
    assert receipt["user_id"] == CANON and receipt["telegram_payer_external_id"] == RAW
    assert receipt["stars_fulfillment_admitted_at_utc"] and receipt["side_effects_done_at_utc"]
    assert get_wallet(CANON).available_tokens == 7 and get_wallet(RAW).available_tokens == 0
    _link(OTHER)
    assert _pay(payload).duplicate
    assert get_wallet(CANON).available_tokens == 7 and get_wallet(OTHER).available_tokens == 0
    replay = _receipt()
    assert replay["user_id"] == CANON and replay["stars_fulfillment_admitted_at_utc"] == receipt["stars_fulfillment_admitted_at_utc"]


@pytest.mark.parametrize("reason",["unverified","foreign","gift-mismatch"])
def test_linked_rejected_receipt_remains_null_even_after_relink(reason):
    if reason == "foreign":
        _link(OTHER)
    else:
        _link(verified=reason!="unverified")
    gift = create_gift_checkout_token(buyer_user_id=OTHER,package_id="practice_start_7") if reason=="gift-mismatch" else ""
    payload = _payload(gift=gift)
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt"):
        _pay(payload)
    saved = _receipt()
    assert saved["user_id"] is None and saved["telegram_payer_external_id"] == RAW
    assert saved["processing_status"] == "action_required" and not saved["stars_fulfillment_admitted_at_utc"]
    _link()
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt"):
        _pay(payload)
    assert _receipt() == saved and get_wallet(CANON).available_tokens == 0


def test_linked_unexpected_admission_failure_rolls_back_fact_before_safe_retry(monkeypatch):
    _link()
    with monkeypatch.context() as m:
        def fail(*_args,**_kwargs):
            raise sqlite3.OperationalError("synthetic transaction failure")
        m.setattr(stars,"_admit_linked_receipt_in_conn",fail)
        with pytest.raises(sqlite3.OperationalError):
            _pay()
    with db() as conn:
        assert not conn.execute("SELECT 1 FROM payments WHERE telegram_charge_id=?", (CHARGE,)).fetchone()
    assert _pay().completed and _receipt()["user_id"] == CANON


def test_linked_gift_payer_and_recipient_use_canonical_wallet_and_verified_route():
    _link()
    recipient = OTHER
    link_channel_to_account(recipient,"max","recipient-exact",verified=True)
    package = "practice_antistress_60"
    token = create_gift_checkout_token(buyer_user_id=CANON,package_id=package)
    result = _pay(_payload(package=package,gift=token),package=package)
    assert result.completed and result.gift_token == token
    assert get_wallet(CANON).available_tokens == get_wallet(RAW).available_tokens == 0
    assert claim_gift_token(gift_token=token,recipient_user_id=recipient,platform="max").ok
    assert get_wallet(recipient).available_tokens == 60
    rows = pending_delivery(user_id=recipient)
    assert rows and {(r["platform"],r["external_user_id"]) for r in rows} == {("max","recipient-exact")}


def test_unbound_charge_only_refund_uses_exact_raw_payer_and_never_attributes_operator():
    _link(OTHER)
    with pytest.raises(stars.StarsPaymentError):
        _pay()
    plan = refunds.preview_stars_refund(CHARGE)
    assert plan.refundable and plan.payment_user_id is None and plan.provider_payer_user_id == RAW
    prepared = refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    assert prepared.tokens == 0 and not prepared.gift_token and not prepared.package_id
    claimed = refunds.claim_stars_refund_attempt(CHARGE,attempt=prepared.attempt)
    assert claimed.status == "provider_inflight" and claimed.provider_payer_user_id == RAW
    with pytest.raises(refunds.StarsRefundError):
        refunds.claim_stars_refund_attempt(CHARGE,attempt=prepared.attempt)
    refunds.mark_stars_refund_provider_succeeded(CHARGE,attempt=prepared.attempt)
    done = refunds.complete_stars_refund(CHARGE)
    assert done.status == "completed" and done.payment_user_id is None
    assert _receipt()["user_id"] is None and _receipt()["provider_status"] == "refunded"
    assert get_wallet(RAW).available_tokens == get_wallet(CANON).available_tokens == 0
    for actor in (RAW,CANON,900001):
        data = export_user_data_snapshot(actor)["tables"]
        assert not any(row["telegram_charge_id"]==CHARGE for row in data.get("payments",[]))
        assert not any(row["telegram_charge_id"]==CHARGE for row in data.get("telegram_stars_refunds",[]))


def test_unbound_exact_bonus_evidence_blocks_charge_only_refund():
    _link(OTHER)
    with pytest.raises(stars.StarsPaymentError):
        _pay()
    assert refunds.preview_stars_refund(CHARGE).refundable
    with db() as conn:
        conn.execute(
            "INSERT INTO bonus_grants(user_id,days,source,related_user_id,granted_at_utc,provider,provider_payment_id)"
            " VALUES(?,1,'synthetic',?,'utc','telegram_stars',?)",(OTHER,CANON,CHARGE),
        )
    assert not refunds.preview_stars_refund(CHARGE).refundable
    with pytest.raises(refunds.StarsRefundError):
        refunds.prepare_stars_refund(CHARGE,requested_by=900001)


def test_refund_attempt_scopes_late_failure_and_ambiguous_success():
    _link()
    assert _pay().completed
    prepared = refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    refunds.claim_stars_refund_attempt(CHARGE,attempt=prepared.attempt)
    refunds.cancel_prepared_stars_refund(CHARGE,error="definite failure",attempt=prepared.attempt)
    second = refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    assert second.attempt == prepared.attempt+1
    refunds.claim_stars_refund_attempt(CHARGE,attempt=second.attempt)
    for stale in (lambda: refunds.cancel_prepared_stars_refund(CHARGE,error="late",attempt=prepared.attempt),
                  lambda: refunds.mark_stars_refund_provider_succeeded(CHARGE,attempt=prepared.attempt)):
        with pytest.raises(refunds.StarsRefundError):
            stale()
    refunds.mark_stars_refund_provider_unknown(CHARGE,attempt=second.attempt,error="timeout")
    assert refunds.preview_stars_refund(CHARGE).status == "provider_unknown" and not refunds.preview_stars_refund(CHARGE).refundable
    with pytest.raises(refunds.StarsRefundError):
        refunds.cancel_prepared_stars_refund(CHARGE,error="ambiguous",attempt=second.attempt)
    assert get_wallet(CANON).available_tokens == 0
    refunds.mark_stars_refund_provider_succeeded(CHARGE,attempt=second.attempt)
    assert refunds.complete_stars_refund(CHARGE).status == "completed"
    assert refunds.complete_stars_refund(CHARGE).status == "completed"


def test_premium_stale_snapshot_blocks_after_refund_and_claim_blocks_refund():
    _link()
    assert _pay(package="practice_antistress_60").completed
    snapshot = pending_delivery(user_id=CANON)[0]
    prepared = refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    assert claim_premium_delivery(snapshot["id"]) is None
    refunds.cancel_prepared_stars_refund(CHARGE,error="not dispatched")
    claimed = claim_premium_delivery(snapshot["id"])
    token = claimed["claim_token"]
    assert premium_delivery_claim_current(snapshot["id"],token)
    assert claim_premium_delivery(snapshot["id"]) is None
    assert not refunds.preview_stars_refund(CHARGE).refundable
    assert not mark_delivery_sent(snapshot["id"],claim_token="f"*32,receipt_digest="a"*64)
    assert mark_delivery_failed(snapshot["id"],"lost ack",claim_token=token,external_attempted=True)
    assert not mark_delivery_sent(snapshot["id"],claim_token=token,receipt_digest="a"*64)
    assert claim_premium_delivery(snapshot["id"]) is None
    assert refunds.preview_stars_refund(CHARGE).reason == "premium_delivery_unconfirmed"


@pytest.mark.asyncio
async def test_exact_premium_claim_rereads_relinked_route_and_ack():
    _link()
    assert _pay(package="practice_antistress_60").completed
    _link(OTHER)
    link_channel_to_account(OTHER,"max","84301",verified=True,replace_existing=True)
    max_sender = MemorySender("max")
    tg_sender = MemorySender("telegram")
    result = await flush_premium_delivery_outbox(senders={"max":max_sender,"telegram":tg_sender})
    assert result.sent == 0  # both original routes were detached by the replacement above
    assert not max_sender.messages and not tg_sender.messages
    link_channel_to_account(CANON,"max","84301",verified=True,replace_existing=True)
    result = await flush_premium_delivery_outbox(senders={"max":max_sender,"telegram":tg_sender})
    assert result.sent == 1 and len(max_sender.messages) == 1 and not tg_sender.messages
    with db() as conn:
        sent=conn.execute("SELECT receipt_digest FROM premium_delivery_outbox WHERE user_id=? AND status='sent'",(CANON,)).fetchone()
        assert len(sent[0]) == 64


def test_linked_private_export_retains_canonical_accounting_without_raw_payload_or_operator_ownership():
    _link()
    assert _pay().completed
    plan = refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    assert plan.payment_user_id == CANON and plan.provider_payer_user_id == RAW
    data = export_user_data_snapshot(CANON)["tables"]
    payment = next(row for row in data["payments"] if row["telegram_charge_id"]==CHARGE)
    refund = next(row for row in data["telegram_stars_refunds"] if row["telegram_charge_id"]==CHARGE)
    assert payment["user_id"] == CANON and payment["amount"] == telegram_stars_price("practice_start_7") and payment["currency"] == "XTR"
    assert refund["payment_user_id"] == CANON and refund["tokens_held"] == 7
    assert "telegram_payer_external_id" not in payment and "payload" not in payment and "provider_raw" not in payment
    assert "telegram_payer_external_id" not in refund
    operator = export_user_data_snapshot(900001)["tables"]
    assert not any(row["telegram_charge_id"]==CHARGE for row in operator.get("telegram_stars_refunds",[]))
    assert _pay(charge="premium-export",package="practice_antistress_60").completed
    outbox = pending_delivery(user_id=CANON)[0]
    assert claim_premium_delivery(outbox["id"])
    exported = export_user_data_snapshot(CANON)["tables"]["premium_delivery_outbox"]
    record = next(row for row in exported if row["id"] == outbox["id"])
    assert record["status"] == "sending" and "claim_token" not in record


def test_yookassa_provider_id_collision_never_reinterprets_an_unbound_stars_charge():
    with pytest.raises(stars.StarsPaymentError):
        stars.record_successful_stars_payment(user_id=RAW,payload="unknown",total_amount=1900,currency="XTR",
                                             telegram_charge_id=CHARGE,provider_charge_id="same-provider-id")
    before = _receipt()
    payload={"event":"payment.succeeded","object":{"id":"same-provider-id","status":"succeeded",
             "amount":{"value":"100.00","currency":"RUB"},"metadata":{"user_id":str(CANON),"kind":"payment"}}}
    result = reconciliation.record_yookassa_webhook(payload)
    assert result.ok and _receipt() == before
    refund = yookassa_refunds.record_yookassa_refund({"event":"refund.succeeded","object":{"id":"same-refund","payment_id":"same-provider-id",
              "status":"succeeded","amount":{"value":"100.00","currency":"RUB"}}})
    assert refund.ok and _receipt() == before
    with db() as conn:
        row=conn.execute("SELECT user_id,currency,provider_status FROM payments WHERE telegram_charge_id='yookassa:same-provider-id'").fetchone()
        assert tuple(row[key] for key in ("user_id","currency","provider_status")) == (CANON,"RUB","refunded")

@pytest.mark.parametrize("linked", [False, True])
def test_concurrent_same_charge_first_success_paid_event_and_grant_are_atomic(monkeypatch, linked):
    if linked:
        _link()
        owner = CANON
        payload = _payload()
    else:
        owner = RAW
        payload = stars.build_stars_payload(buyer_user_id=RAW, package_id="practice_start_7")
    barrier = Barrier(2)
    original = stars._mark_payment_done

    def complete_together(charge_id, *, order):
        barrier.wait(timeout=10)
        return original(charge_id, order=order)

    monkeypatch.setattr(stars, "_mark_payment_done", complete_together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: _pay(payload), range(2)))
    assert all(result.completed for result in results)
    assert sorted(result.duplicate for result in results) == [False, True]
    assert get_wallet(owner).available_tokens == 7
    if linked:
        assert get_wallet(RAW).available_tokens == 0
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE telegram_charge_id=?", (CHARGE,)).fetchone()[0] == 1
        for table in ("payment_token_grants", "practice_token_lots"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table} WHERE provider='telegram_stars' AND provider_payment_id=?", (CHARGE,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_paid'", (owner,)).fetchone()[0] == 1
    assert _receipt()["side_effects_done_at_utc"]


def test_completion_event_failure_rolls_back_completion_but_replay_recovers_exact_grant(monkeypatch):
    _link()
    with monkeypatch.context() as m:
        original = stars.log_event

        def fail_paid(user_id, name, meta=None, *, conn=None):
            if name == "telegram_stars_paid":
                assert conn is not None
                original(user_id, name, meta, conn=conn)
                raise sqlite3.OperationalError("synthetic event failure after insert")
            return original(user_id, name, meta, conn=conn)

        m.setattr(stars, "log_event", fail_paid)
        with pytest.raises(stars.StarsPaymentError, match="post_payment_processing_failed"):
            _pay()
    assert get_wallet(CANON).available_tokens == 7
    assert not _receipt()["side_effects_done_at_utc"]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_paid'", (CANON,)).fetchone()[0] == 0
    result = _pay()
    assert result.completed and not result.duplicate and get_wallet(CANON).available_tokens == 7
    assert _pay().duplicate
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_paid'", (CANON,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?", (CHARGE,)).fetchone()[0] == 1


@pytest.mark.asyncio
async def test_real_handler_concurrent_receipt_reports_one_first_and_one_duplicate(monkeypatch):
    from aiogram.types import Chat, Message, SuccessfulPayment, User
    from handlers import payments as handler

    _link()
    barrier = Barrier(2)
    original = stars._mark_payment_done
    answers = []

    def complete_together(charge_id, *, order):
        barrier.wait(timeout=10)
        return original(charge_id, order=order)

    async def answer(message, text, **_kwargs):
        answers.append((message.message_id, text))

    monkeypatch.setattr(stars, "_mark_payment_done", complete_together)
    monkeypatch.setattr(Message, "answer", answer)
    payment = SuccessfulPayment(
        currency="XTR", total_amount=telegram_stars_price("practice_start_7"), invoice_payload=_payload(),
        telegram_payment_charge_id=CHARGE, provider_payment_charge_id=CHARGE+"-provider",
    )
    messages = [Message(message_id=i, date=datetime.now(timezone.utc), chat=Chat(id=RAW, type="private"),
                        from_user=User(id=RAW, is_bot=False, first_name="Synthetic"), successful_payment=payment)
                for i in (1, 2)]
    await asyncio.gather(*(handler._successful_payment(message) for message in messages))
    assert len(answers) == 2
    assert sum("Практики начислены" in text for _, text in answers) == 1
    assert sum("Повторного начисления не было" in text for _, text in answers) == 1
    assert get_wallet(CANON).available_tokens == 7 and get_wallet(RAW).available_tokens == 0
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_paid'", (CANON,)).fetchone()[0] == 1
