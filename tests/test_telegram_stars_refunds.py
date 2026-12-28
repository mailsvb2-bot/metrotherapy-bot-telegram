from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from handlers import payments as payment_handler
from services.db import db
from services.gift_claims import claim_gift_token, create_gift_checkout_token
from services.payments import telegram_stars
from services.payments.telegram_stars import build_stars_payload, record_successful_stars_payment
from services.payments.telegram_stars_refunds import (
    cancel_prepared_stars_refund,
    complete_stars_refund,
    claim_stars_refund_attempt,
    mark_stars_refund_provider_succeeded,
    prepare_stars_refund,
    preview_stars_refund,
)
from services.practice_token_contract import telegram_stars_price
from services.practice_tokens import get_wallet, reserve_practice


def _charge(label: str) -> str:
    return f"stars-refund-{label}-{uuid.uuid4().hex}"


def _pay(monkeypatch, *, user_id: int, package_id: str, charge_id: str, gift_token: str = "") -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    payload = build_stars_payload(
        buyer_user_id=user_id,
        package_id=package_id,
        gift_token=gift_token,
    )
    record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=telegram_stars_price(package_id),
        currency="XTR",
        telegram_charge_id=charge_id,
    )


def test_stars_refund_hold_can_be_released_and_retried(monkeypatch) -> None:
    user_id = 782001
    charge_id = _charge("retry")
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=charge_id)

    plan = preview_stars_refund(charge_id)
    assert plan.refundable is True
    assert plan.tokens == 7

    prepared = prepare_stars_refund(charge_id, requested_by=900001)
    assert prepared.status == "prepared"
    assert get_wallet(user_id).available_tokens == 0

    cancelled = cancel_prepared_stars_refund(charge_id, error="provider unavailable")
    assert cancelled.refundable is True
    assert get_wallet(user_id).available_tokens == 7

    prepared_again = prepare_stars_refund(charge_id, requested_by=900001)
    assert prepared_again.status == "prepared"
    assert prepared_again.attempt == 2
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    completed = complete_stars_refund(charge_id)
    duplicate = complete_stars_refund(charge_id)

    assert completed.status == "completed"
    assert duplicate.status == "completed"
    wallet = get_wallet(user_id)
    assert wallet.available_tokens == 0
    with db() as conn:
        wallet_row = conn.execute(
            "SELECT refunded_tokens FROM practice_wallets WHERE user_id=?",
            (user_id,),
        ).fetchone()
        payment = conn.execute(
            "SELECT provider_status, processing_status FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
        finalized = conn.execute(
            "SELECT COUNT(*) AS n FROM practice_ledger WHERE idempotency_key LIKE ?",
            (f"stars_refund_finalize:{charge_id}:%",),
        ).fetchone()
    assert int(wallet_row["refunded_tokens"]) == 7
    assert payment["provider_status"] == "refunded"
    assert payment["processing_status"] == "refunded"
    assert int(finalized["n"]) == 1


def test_stars_refund_is_blocked_after_any_purchased_practice_is_reserved(monkeypatch) -> None:
    user_id = 782011
    charge_id = _charge("used")
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=charge_id)
    reserved, _wallet, reservation_id = reserve_practice(user_id, audio_anchor=991001)
    assert reserved is True
    assert reservation_id

    plan = preview_stars_refund(charge_id)

    assert plan.refundable is False
    assert plan.reason == "purchased_practices_already_used_or_reserved"


def test_charged_payment_without_entitlement_can_still_be_refunded(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    user_id = 782016
    charge_id = _charge("manual-recovery")
    with pytest.raises(telegram_stars.StarsPaymentError):
        record_successful_stars_payment(
            user_id=user_id,
            payload="invalid-after-charge",
            total_amount=1900,
            currency="XTR",
            telegram_charge_id=charge_id,
        )

    plan = preview_stars_refund(charge_id)
    assert plan.refundable is True
    assert plan.reason == "charged_without_entitlement"
    assert plan.tokens == 0

    prepare_stars_refund(charge_id, requested_by=900001)
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    assert complete_stars_refund(charge_id).status == "completed"


def test_unclaimed_stars_gift_can_be_refunded(monkeypatch) -> None:
    buyer_id = 782021
    charge_id = _charge("gift")
    gift_token = create_gift_checkout_token(
        buyer_user_id=buyer_id,
        package_id="practice_start_7",
        source_platform="telegram",
    )
    _pay(
        monkeypatch,
        user_id=buyer_id,
        package_id="practice_start_7",
        charge_id=charge_id,
        gift_token=gift_token,
    )

    assert preview_stars_refund(charge_id).reason == "gift_unclaimed"
    prepare_stars_refund(charge_id, requested_by=900001)
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    complete_stars_refund(charge_id)

    with db() as conn:
        gift = conn.execute(
            "SELECT status FROM gift_claims WHERE gift_token=?",
            (gift_token,),
        ).fetchone()
    assert gift["status"] == "refunded"


def test_claimed_stars_gift_requires_manual_review(monkeypatch) -> None:
    buyer_id = 782031
    recipient_id = 782032
    charge_id = _charge("claimed-gift")
    gift_token = create_gift_checkout_token(
        buyer_user_id=buyer_id,
        package_id="practice_start_7",
        source_platform="telegram",
    )
    _pay(
        monkeypatch,
        user_id=buyer_id,
        package_id="practice_start_7",
        charge_id=charge_id,
        gift_token=gift_token,
    )
    assert claim_gift_token(
        gift_token=gift_token,
        recipient_user_id=recipient_id,
        platform="telegram",
    ).ok

    plan = preview_stars_refund(charge_id)

    assert plan.refundable is False
    assert plan.reason == "gift_already_claimed"


def test_pending_premium_side_effects_are_cancelled_on_refund(monkeypatch) -> None:
    user_id = 782041
    charge_id = _charge("premium")
    _pay(monkeypatch, user_id=user_id, package_id="practice_antistress_60", charge_id=charge_id)

    assert preview_stars_refund(charge_id).refundable is True
    prepare_stars_refund(charge_id, requested_by=900001)
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    complete_stars_refund(charge_id)

    with db() as conn:
        entitlements = conn.execute(
            "SELECT DISTINCT status FROM premium_entitlements WHERE provider='telegram_stars' AND provider_payment_id=?",
            (charge_id,),
        ).fetchall()
        outbox = conn.execute(
            "SELECT DISTINCT status FROM premium_delivery_outbox WHERE idempotency_key LIKE ?",
            (f"premium_delivery:telegram_stars:{charge_id}:%",),
        ).fetchall()
    assert {row["status"] for row in entitlements} == {"revoked"}
    assert {row["status"] for row in outbox} == {"cancelled"}


@pytest.mark.asyncio
async def test_admin_refund_command_requires_preview_then_confirmation(monkeypatch) -> None:
    user_id = 782051
    charge_id = _charge("handler")
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=charge_id)
    monkeypatch.setattr(payment_handler, "is_platform_admin", lambda _user_id: True)
    monkeypatch.setattr(payment_handler, "log_event", lambda *args, **kwargs: None)

    answers: list[str] = []
    provider_calls: list[tuple[int, str]] = []

    class FakeBot:
        async def refund_star_payment(self, *, user_id: int, telegram_payment_charge_id: str) -> bool:
            provider_calls.append((user_id, telegram_payment_charge_id))
            return True

    async def answer(text: str, **_kwargs) -> None:
        answers.append(text)

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=900001,is_bot=False),
        chat=SimpleNamespace(id=900001,type="private"),
        text=f"/refundstars {charge_id}",
        answer=answer,
        bot=FakeBot(),
    )
    await payment_handler.cmd_refund_stars(message)  # type: ignore[arg-type]
    assert provider_calls == []
    assert "CONFIRM" in answers[-1]

    message.text = f"/refundstars {charge_id} CONFIRM"
    await payment_handler.cmd_refund_stars(message)  # type: ignore[arg-type]

    assert provider_calls == [(user_id, charge_id)]
    assert "Stars возвращены" in answers[-1]
    assert preview_stars_refund(charge_id).status == "completed"


@pytest.mark.asyncio
async def test_ambiguous_provider_timeout_keeps_entitlement_held_without_automatic_retry(monkeypatch) -> None:
    user_id = 782061
    charge_id = _charge("timeout")
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=charge_id)
    monkeypatch.setattr(payment_handler, "is_platform_admin", lambda _user_id: True)

    answers: list[str] = []
    calls: list[str] = []

    class FakeBot:
        async def refund_star_payment(self, *, user_id: int, telegram_payment_charge_id: str) -> bool:
            calls.append(telegram_payment_charge_id)
            raise asyncio.TimeoutError

    async def answer(text: str, **_kwargs) -> None:
        answers.append(text)

    message = SimpleNamespace(
        from_user=SimpleNamespace(id=900001,is_bot=False),
        chat=SimpleNamespace(id=900001,type="private"),
        text=f"/refundstars {charge_id} CONFIRM",
        answer=answer,
        bot=FakeBot(),
    )
    await payment_handler.cmd_refund_stars(message)  # type: ignore[arg-type]

    assert preview_stars_refund(charge_id).status == "provider_unknown"
    assert get_wallet(user_id).available_tokens == 0
    assert "остаётся временно удержанным" in answers[-1]
    await payment_handler.cmd_refund_stars(message)
    assert calls == [charge_id] and not preview_stars_refund(charge_id).refundable


def test_already_refunded_provider_error_accepts_bot_api_code() -> None:
    exc = RuntimeError("Bad Request: PAYMENT_ALREADY_REFUNDED")

    assert payment_handler._already_refunded_error(exc) is True


def test_refund_cannot_use_tokens_from_a_later_purchase(monkeypatch) -> None:
    user_id = 782071
    first_charge = _charge("first-used")
    second_charge = _charge("second-intact")
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=first_charge)

    reserved, _wallet, reservation_id = reserve_practice(user_id, audio_anchor=991071)
    assert reserved is True
    assert reservation_id
    # A later package restores the aggregate wallet above the first grant size.
    # Refundability must still be decided from the exact first payment lot.
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=second_charge)
    assert get_wallet(user_id).available_tokens >= 7

    first = preview_stars_refund(first_charge)
    second = preview_stars_refund(second_charge)

    assert first.refundable is False
    assert first.reason == "purchased_practices_already_used_or_reserved"
    assert second.refundable is True


def test_successful_payment_replays_preserve_refund_and_never_resend_gift(monkeypatch) -> None:
    user_id = 782091
    charge_id = _charge("replay-after-refund")
    token = create_gift_checkout_token(
        buyer_user_id=user_id, package_id="practice_start_7", source_platform="telegram"
    )
    _pay(monkeypatch, user_id=user_id, package_id="practice_start_7", charge_id=charge_id, gift_token=token)
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7", gift_token=token)
    amount = telegram_stars_price("practice_start_7")

    def replay():
        return record_successful_stars_payment(
            user_id=user_id, payload=payload, total_amount=amount, currency="XTR", telegram_charge_id=charge_id
        )

    prepare_stars_refund(charge_id, requested_by=900001)
    pending = replay()
    assert pending.refund_status == "prepared" and not pending.gift_token and not pending.completed
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    assert replay().refund_status == "provider_refunded"
    complete_stars_refund(charge_id)
    result = replay()
    assert result.refund_status == "completed" and not result.gift_token and not result.completed
    with db() as conn:
        pay = conn.execute("SELECT provider_status,processing_status FROM payments WHERE telegram_charge_id=?", (charge_id,)).fetchone()
        gift = conn.execute("SELECT status FROM gift_claims WHERE gift_token=?", (token,)).fetchone()
    assert pay["provider_status"] == pay["processing_status"] == "refunded"
    assert gift["status"] == "refunded"
    assert get_wallet(user_id).available_tokens == 0


def test_refunded_unfulfilled_payment_is_never_granted_on_late_replay(monkeypatch) -> None:
    user_id = 782092
    charge_id = _charge("refund-before-fulfillment")
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    with monkeypatch.context() as m:
        def reject(**kwargs):
            raise RuntimeError("synthetic grant failure")
        m.setattr(telegram_stars, "grant_tokens_for_payment", reject)
        with pytest.raises(telegram_stars.StarsPaymentError, match="processing_failed"):
            record_successful_stars_payment(user_id=user_id, payload=payload,total_amount=amount,currency="XTR",telegram_charge_id=charge_id)
    plan = prepare_stars_refund(charge_id, requested_by=900001)
    assert plan.tokens == 0
    provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
    mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
    complete_stars_refund(charge_id)
    result = record_successful_stars_payment(user_id=user_id,payload=payload,total_amount=amount,currency="XTR",telegram_charge_id=charge_id)
    assert result.refund_status == "completed"
    assert get_wallet(user_id).available_tokens == 0
    with db() as conn:
        row = conn.execute("SELECT provider_status,processing_status,side_effects_done_at_utc FROM payments WHERE telegram_charge_id=?", (charge_id,)).fetchone()
    assert row["provider_status"] == row["processing_status"] == "refunded"
    assert not row["side_effects_done_at_utc"]


def test_refund_preview_cannot_overtake_a_restarted_grant(monkeypatch) -> None:
    from services.payments import telegram_stars_refunds

    user_id = 782093
    charge_id = _charge("stale-preview")
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")
    with monkeypatch.context() as m:
        def reject(**kwargs):
            raise RuntimeError("synthetic grant failure")
        m.setattr(telegram_stars, "grant_tokens_for_payment", reject)
        with pytest.raises(telegram_stars.StarsPaymentError, match="processing_failed"):
            record_successful_stars_payment(user_id=user_id,payload=payload,total_amount=amount,currency="XTR",telegram_charge_id=charge_id)

    stale = preview_stars_refund(charge_id)
    assert stale.reason == "charged_without_entitlement"
    assert telegram_stars._record_validated_payment_fact(
        order=telegram_stars.parse_stars_payload(payload), charge_id=charge_id,
        provider_charge_id="", payload=payload, amount=amount,
    ) == ""
    monkeypatch.setattr(telegram_stars_refunds, "preview_stars_refund", lambda _charge: stale)
    with pytest.raises(telegram_stars_refunds.StarsRefundError, match="payment_entitlement_not_settled"):
        prepare_stars_refund(charge_id, requested_by=900001)


def test_refund_admitted_before_guarded_grant_cannot_be_followed_by_credit(monkeypatch) -> None:
    user_id = 782094
    charge_id = _charge("guarded-grant")
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")
    original_grant = telegram_stars.grant_tokens_for_payment

    def refund_before_grant(**kwargs):
        # A concurrent failed attempt has exposed action_required while this
        # invocation is paused immediately before the canonical wallet mutation.
        telegram_stars._mark_payment_error(charge_id, RuntimeError("another attempt failed"))
        assert prepare_stars_refund(charge_id, requested_by=900001).tokens == 0
        provider_claim = claim_stars_refund_attempt(charge_id, attempt=preview_stars_refund(charge_id).attempt)
        mark_stars_refund_provider_succeeded(charge_id, attempt=provider_claim.attempt)
        complete_stars_refund(charge_id)
        return original_grant(**kwargs)

    monkeypatch.setattr(telegram_stars, "grant_tokens_for_payment", refund_before_grant)
    result = record_successful_stars_payment(user_id=user_id,payload=payload,total_amount=amount,currency="XTR",telegram_charge_id=charge_id)
    assert result.refund_status == "completed"
    assert get_wallet(user_id).available_tokens == 0
    assert record_successful_stars_payment(user_id=user_id,payload=payload,total_amount=amount,currency="XTR",telegram_charge_id=charge_id).refund_status == "completed"


@pytest.mark.asyncio
async def test_user_sees_refund_and_never_receives_old_gift_code(monkeypatch) -> None:
    sent = []
    async def answer(text, **kwargs):
        sent.append(text)
    async def no_gift(*args, **kwargs):
        pytest.fail("refund replay must not deliver a gift link")
    monkeypatch.setattr(payment_handler, "deliver_gift_message", no_gift)
    monkeypatch.setattr(payment_handler, "record_successful_stars_payment", lambda **kwargs:
        telegram_stars.StarsPaymentResult(completed=False, duplicate=True, package_id="", refund_status="completed"))
    message = SimpleNamespace(
        from_user=SimpleNamespace(id=782095, is_bot=False), answer=answer,
        chat=SimpleNamespace(id=782095, type="private"),
        successful_payment=SimpleNamespace(currency="XTR",invoice_payload="synthetic",total_amount=10,
                                           telegram_payment_charge_id="synthetic",provider_payment_charge_id="")
    )
    await payment_handler._successful_payment(message)
    assert len(sent) == 1 and "уже возвращён" in sent[0] and "Повторного начисления" in sent[0]
