from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest

from handlers import payments as payment_handler
from services.db import db
from services.gift_claims import create_gift_checkout_token
from services.payments import telegram_stars as stars
from services.practice_package_prices import telegram_stars_price

PAYER = 74201
CHARGE = "synthetic-unbound-receipt"


def _record(**overrides):
    args = {
        "user_id":PAYER,
        "payload":"unknown-receipt",
        "total_amount":telegram_stars_price("practice_start_7"),
        "currency":"XTR",
        "telegram_charge_id":CHARGE,
        "provider_charge_id":"synthetic-provider",
    }
    args.update(overrides)
    return stars.record_successful_stars_payment(**args)


def _payment(charge=CHARGE):
    with db() as conn:
        return dict(conn.execute(
            "SELECT user_id,telegram_payer_external_id,stars_fulfillment_admitted_at_utc,payload,"
            "amount,currency,provider_charge_id,processing_status,problem,side_effects_done_at_utc "
            "FROM payments WHERE telegram_charge_id=?", (charge,),
        ).fetchone())


def _assert_no_effect(charge=CHARGE):
    with db() as conn:
        for table in ("gift_claims","payment_token_grants","practice_token_lots","practice_ledger",
                      "bonus_grants","premium_entitlements","consultation_requests"):
            assert conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE provider='telegram_stars' AND provider_payment_id=?", (charge,),
            ).fetchone()[0] == 0, table
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE telegram_charge_id=?", (charge,)).fetchone()[0] == 1


@pytest.mark.parametrize("case", ["unknown","padded-v3","malformed-v1","noncanonical-v1","foreign-v1","wrong-amount","wrong-currency","unsafe-chat"])
def test_new_rejected_stars_charge_has_exact_raw_payer_but_no_account_or_effect(case):
    payload = stars.build_stars_payload(buyer_user_id=PAYER,package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")
    currency = "XTR"
    private = True
    if case == "unknown":
        payload = "not-a-stars-invoice"
    elif case == "padded-v3":
        payload = " xtr:v3:forged "
    elif case == "malformed-v1":
        payload = "xtr:v1:bad"
    elif case == "noncanonical-v1":
        payload = payload.replace(":practice_start_7:",": practice_start_7 :")
    elif case == "foreign-v1":
        payload = stars.build_stars_payload(buyer_user_id=PAYER+1,package_id="practice_start_7")
    elif case == "wrong-amount":
        amount += 1
    elif case == "wrong-currency":
        currency = " xtr "
    else:
        private = False
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
        _record(payload=payload,total_amount=amount,currency=currency,private_chat=private)
    saved = _payment()
    assert saved["user_id"] is None and saved["telegram_payer_external_id"] == PAYER
    assert saved["payload"] == payload and saved["amount"] == amount and saved["currency"] == currency
    assert saved["provider_charge_id"] == "synthetic-provider"
    assert saved["stars_fulfillment_admitted_at_utc"] is None and saved["side_effects_done_at_utc"] is None
    assert saved["processing_status"] == "action_required" and saved["problem"]
    _assert_no_effect()
    # A safer private delivery does not reopen a prior terminal quarantine.
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
        _record(payload=payload,total_amount=amount,currency=currency,private_chat=True)
    assert _payment() == saved
    _assert_no_effect()


def test_rejected_stars_same_charge_concurrent_replays_keep_one_unchanged_unbound_fact():
    def attempt(_index):
        with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
            _record()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(attempt,range(2)))
    saved = _payment()
    assert saved["user_id"] is None and saved["telegram_payer_external_id"] == PAYER
    assert saved["processing_status"] == "action_required"
    _assert_no_effect()


@pytest.mark.parametrize("changed", ["user_id","payload","total_amount","currency","provider_charge_id"])
def test_conflicting_raw_charge_replay_never_rewrites_original_fact(changed):
    with pytest.raises(stars.StarsPaymentError, match="unbound_receipt_requires_linked_reader"):
        _record()
    old = _payment()
    change = {"user_id":PAYER+1,"payload":"another","total_amount":1,"currency":"RUB",
              "provider_charge_id":"different"}[changed]
    with pytest.raises(stars.StarsPaymentError, match="stars_payment_.*_conflict"):
        _record(**{changed:change})
    assert _payment() == old
    _assert_no_effect()


def test_provider_charge_one_time_exact_enrichment_and_legacy_grant_replay():
    payload = stars.build_stars_payload(buyer_user_id=PAYER,package_id="practice_start_7")
    first = _record(payload=payload,provider_charge_id="")
    assert first.completed and not first.duplicate
    old = _payment()
    assert old["user_id"] == PAYER and old["telegram_payer_external_id"] is None
    assert old["provider_charge_id"] is None and old["side_effects_done_at_utc"]
    repeat = _record(payload=payload,provider_charge_id="newly-known")
    assert repeat.completed and repeat.duplicate
    enriched = _payment()
    assert enriched == {**old,"provider_charge_id":"newly-known"}
    for conflicting in ("","different"):
        with pytest.raises(stars.StarsPaymentError, match="provider_charge_conflict"):
            _record(payload=payload,provider_charge_id=conflicting)
    assert _payment() == enriched
    with db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?",
            (CHARGE,),
        ).fetchone()[0] == 1


def test_second_stars_charge_cannot_retarget_exact_paid_gift():
    token = create_gift_checkout_token(buyer_user_id=PAYER,package_id="practice_start_7")
    payload = stars.build_stars_payload(buyer_user_id=PAYER,package_id="practice_start_7",gift_token=token)
    assert _record(payload=payload).completed
    with pytest.raises(stars.StarsPaymentError, match="post_payment_processing_failed"):
        _record(payload=payload,telegram_charge_id="other-charge")
    with db() as conn:
        row=conn.execute("SELECT provider,provider_payment_id FROM gift_claims WHERE gift_token=?", (token,)).fetchone()
        assert tuple(row) == ("telegram_stars",CHARGE)
    assert _payment("other-charge")["processing_status"] == "action_required"
    _assert_no_effect("other-charge")


@pytest.mark.asyncio
@pytest.mark.parametrize("case",["group","foreign-private","bot","missing"])
async def test_real_stars_handler_never_exposes_payment_or_link_to_wrong_chat(monkeypatch,case):
    from aiogram.types import Chat, Message, SuccessfulPayment, User

    token = create_gift_checkout_token(buyer_user_id=PAYER,package_id="practice_start_7")
    payload = stars.build_stars_payload(buyer_user_id=PAYER,package_id="practice_start_7",gift_token=token)
    actor = None if case == "missing" else User(id=PAYER,is_bot=case=="bot",first_name="Synthetic")
    chat = Chat(id=-74201 if case=="group" else PAYER+1 if case=="foreign-private" else PAYER,
                type="group" if case=="group" else "private")
    receipt = SuccessfulPayment(
        currency="XTR",total_amount=telegram_stars_price("practice_start_7"),invoice_payload=payload,
        telegram_payment_charge_id=CHARGE,provider_payment_charge_id="synthetic-provider",
    )
    message = Message(message_id=1,date=datetime.now(timezone.utc),chat=chat,from_user=actor,successful_payment=receipt)

    async def forbidden(*_args,**_kwargs):
        raise AssertionError("no response or gift link in wrong chat")

    monkeypatch.setattr(Message,"answer",forbidden)
    monkeypatch.setattr(payment_handler,"deliver_gift_message",forbidden)
    await payment_handler._successful_payment(message)
    with db() as conn:
        row=conn.execute("SELECT user_id,telegram_payer_external_id FROM payments WHERE telegram_charge_id=?", (CHARGE,)).fetchone()
        gift=conn.execute("SELECT status,provider_payment_id FROM gift_claims WHERE gift_token=?", (token,)).fetchone()
        assert gift["status"] == "created" and not gift["provider_payment_id"]
    if case in {"bot","missing"}:
        assert row is None
    else:
        assert tuple(row) == (None,PAYER)
        _assert_no_effect()


@pytest.mark.asyncio
async def test_bot_precheckout_cannot_admit_new_invoice(monkeypatch):
    from aiogram.types import PreCheckoutQuery, User

    answers = []

    async def answer(_self,**kwargs):
        answers.append(kwargs)

    def forbidden(**_kwargs):
        raise AssertionError("non-human actor cannot reach order validation")

    monkeypatch.setattr(PreCheckoutQuery,"answer",answer)
    monkeypatch.setattr(payment_handler,"validate_stars_pre_checkout",forbidden)
    pre=PreCheckoutQuery(id="synthetic",from_user=User(id=PAYER,is_bot=True,first_name="Bot"),
                         currency="XTR",total_amount=1,invoice_payload="synthetic")
    await payment_handler._pre_checkout(pre)
    assert len(answers) == 1 and answers[0]["ok"] is False
