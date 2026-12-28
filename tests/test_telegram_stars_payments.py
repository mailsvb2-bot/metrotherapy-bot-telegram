from __future__ import annotations

import sqlite3
from types import SimpleNamespace

import pytest

from handlers import payments as payment_handler
from services.db import db
from services.gift_claims import claim_gift_token, create_gift_checkout_token
from services.payments import telegram_stars
from services.payments.telegram_stars import (
    STARS_CURRENCY,
    build_stars_payload,
    parse_stars_payload,
    record_successful_stars_payment,
    send_stars_invoice,
    validate_stars_pre_checkout,
)
from services.practice_token_contract import telegram_stars_price
from services.practice_tokens import get_wallet


def test_stars_payload_is_user_bound_and_amount_checked() -> None:
    payload = build_stars_payload(buyer_user_id=781001, package_id="practice_start_7")
    order = parse_stars_payload(payload)

    assert order.buyer_user_id == 781001
    assert order.package_id == "practice_start_7"
    assert order.gift_token == ""
    assert (
        validate_stars_pre_checkout(
            payload=payload,
            user_id=781001,
            currency="XTR",
            total_amount=telegram_stars_price("practice_start_7"),
        )
        is None
    )
    assert validate_stars_pre_checkout(
        payload=payload,
        user_id=781002,
        currency="XTR",
        total_amount=telegram_stars_price("practice_start_7"),
    )
    assert validate_stars_pre_checkout(
        payload=payload,
        user_id=781001,
        currency="XTR",
        total_amount=1,
    )


def test_stars_price_can_be_changed_without_changing_ruble_price(monkeypatch) -> None:
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7", "1777")
    assert telegram_stars_price("practice_start_7") == 1777


def test_successful_stars_payment_grants_once_and_records_charge(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    user_id = 781011
    charge_id = "stars-charge-integration-781011"
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")

    first = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency=STARS_CURRENCY,
        telegram_charge_id=charge_id,
    )
    second = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency=STARS_CURRENCY,
        telegram_charge_id=charge_id,
    )

    assert first.completed is True
    assert first.duplicate is False
    assert first.wallet_balance == 7
    assert second.completed is True
    assert second.duplicate is True
    assert get_wallet(user_id).available_tokens == 7

    with db() as conn:
        payment = conn.execute(
            "SELECT currency, amount, processing_status, side_effects_done_at_utc FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
        grants = conn.execute(
            "SELECT COUNT(*) AS n FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?",
            (charge_id,),
        ).fetchone()
    assert payment["currency"] == "XTR"
    assert int(payment["amount"]) == amount
    assert payment["processing_status"] == "side_effects_done"
    assert payment["side_effects_done_at_utc"]
    assert int(grants["n"]) == 1


def test_stars_gift_marks_claim_without_crediting_buyer(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    buyer_id = 781021
    recipient_id = 781022
    token = create_gift_checkout_token(
        buyer_user_id=buyer_id,
        package_id="practice_start_7",
        source_platform="telegram",
    )
    payload = build_stars_payload(
        buyer_user_id=buyer_id,
        package_id="practice_start_7",
        gift_token=token,
    )

    result = record_successful_stars_payment(
        user_id=buyer_id,
        payload=payload,
        total_amount=telegram_stars_price("practice_start_7"),
        currency="XTR",
        telegram_charge_id="stars-gift-charge-781021",
    )

    assert result.gift_token == token
    assert get_wallet(buyer_id).available_tokens == 0
    claimed = claim_gift_token(
        gift_token=token,
        recipient_user_id=recipient_id,
        platform="telegram",
    )
    assert claimed.ok is True
    assert get_wallet(recipient_id).available_tokens == 7


@pytest.mark.asyncio
async def test_invoice_uses_xtr_without_external_provider_token(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    monkeypatch.setenv("PAY_PROVIDER_TOKEN", "TEST:legacy-provider-must-not-leak")
    captured = {}

    class FakeMessage:
        from_user = SimpleNamespace(id=781031, is_bot=False)
        chat = SimpleNamespace(id=781031, type="private")

        async def answer_invoice(self, **kwargs):
            captured.update(kwargs)

    token = await send_stars_invoice(
        FakeMessage(),  # type: ignore[arg-type]
        package_id="practice_start_7",
        as_gift=False,
    )

    assert token == ""
    assert captured["currency"] == "XTR"
    assert "provider_token" not in captured
    assert len(captured["prices"]) == 1
    assert captured["prices"][0].amount == telegram_stars_price("practice_start_7")
    assert parse_stars_payload(captured["payload"]).buyer_user_id == 781031


@pytest.mark.asyncio
async def test_non_xtr_pre_checkout_is_rejected_without_legacy_fallback(monkeypatch) -> None:
    calls: list[dict] = []

    async def unexpected_legacy(_pre):
        raise AssertionError("legacy RUB pre-checkout must stay unreachable")

    monkeypatch.setattr(payment_handler, "legacy_pre_checkout", unexpected_legacy, raising=False)

    async def answer(**kwargs):
        calls.append(kwargs)

    pre = SimpleNamespace(currency="RUB", answer=answer)
    await payment_handler._pre_checkout(pre)  # noqa: SLF001
    assert len(calls) == 1
    assert calls[0]["ok"] is False
    assert calls[0]["error_message"]


@pytest.mark.asyncio
async def test_non_xtr_successful_payment_stays_on_legacy_path(monkeypatch) -> None:
    calls = []

    async def fake_legacy(message):
        calls.append(message)

    monkeypatch.setattr(payment_handler, "legacy_successful_payment", fake_legacy)
    payment = SimpleNamespace(currency="RUB")
    message = SimpleNamespace(successful_payment=payment)
    await payment_handler._successful_payment(message)  # noqa: SLF001
    assert calls == [message]


def test_successful_payment_survives_stars_feature_flag_change(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    user_id = 781151
    charge_id = "stars-flag-race-781151"
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")
    amount = telegram_stars_price("practice_start_7")

    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "0")
    result = record_successful_stars_payment(
        user_id=user_id,
        payload=payload,
        total_amount=amount,
        currency=STARS_CURRENCY,
        telegram_charge_id=charge_id,
    )

    assert result.completed is True
    assert get_wallet(user_id).available_tokens == 7
    with db() as conn:
        payment = conn.execute(
            "SELECT processing_status FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
    assert payment["processing_status"] == "side_effects_done"


def test_invalid_successful_payment_is_persisted_for_manual_recovery(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    charge_id = "stars-invalid-payload-781061"

    with pytest.raises(telegram_stars.StarsPaymentError):
        record_successful_stars_payment(
            user_id=781061,
            payload="broken-payload",
            total_amount=1900,
            currency=STARS_CURRENCY,
            telegram_charge_id=charge_id,
        )

    with db() as conn:
        payment = conn.execute(
            """
            SELECT user_id, telegram_payer_external_id, stars_fulfillment_admitted_at_utc,
                   amount, currency, provider_status, processing_status, problem
            FROM payments
            WHERE telegram_charge_id=?
            """.strip(),
            (charge_id,),
        ).fetchone()
    assert payment["user_id"] is None
    assert payment["telegram_payer_external_id"] == 781061
    assert payment["stars_fulfillment_admitted_at_utc"] is None
    assert int(payment["amount"]) == 1900
    assert payment["currency"] == STARS_CURRENCY
    assert payment["provider_status"] == "succeeded"
    assert payment["processing_status"] == "action_required"
    assert payment["problem"]


def test_database_failure_during_grant_is_marked_for_manual_recovery(monkeypatch) -> None:
    monkeypatch.setattr(telegram_stars, "log_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        telegram_stars,
        "grant_tokens_for_payment",
        lambda **_kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("grant unavailable")),
    )
    user_id = 781071
    charge_id = "stars-grant-db-failure-781071"
    payload = build_stars_payload(buyer_user_id=user_id, package_id="practice_start_7")

    with pytest.raises(telegram_stars.StarsPaymentError):
        record_successful_stars_payment(
            user_id=user_id,
            payload=payload,
            total_amount=telegram_stars_price("practice_start_7"),
            currency=STARS_CURRENCY,
            telegram_charge_id=charge_id,
        )

    with db() as conn:
        payment = conn.execute(
            "SELECT processing_status, problem FROM payments WHERE telegram_charge_id=?",
            (charge_id,),
        ).fetchone()
    assert payment["processing_status"] == "action_required"
    assert "OperationalError" in payment["problem"]


@pytest.mark.asyncio
@pytest.mark.parametrize("as_gift", [False, True])
async def test_bot_authored_stars_callback_uses_human_payer_through_receipt_and_grant(monkeypatch, as_gift):
    from datetime import datetime, timezone

    from aiogram.types import CallbackQuery, Chat, Message, PreCheckoutQuery, SuccessfulPayment, User as TelegramUser
    from services.messenger.entrypoints import register_user_entry
    from services.payments import stars_invoice_transport

    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    buyer = TelegramUser(id=781091, is_bot=False, first_name="Покупатель")
    bot_author = TelegramUser(id=78199001, is_bot=True, first_name="Synthetic Bot")
    foreign = TelegramUser(id=781093, is_bot=False, first_name="Другой")
    assert register_user_entry(buyer.id, platform="telegram", external_user_id=str(buyer.id)).user_id == buyer.id
    invoices, answers, pre_answers = [], [], []

    class LocalBot:
        async def create_invoice_link(self, **kwargs):
            invoices.append(kwargs)
            return "https://t.me/$hermetic-stars-invoice"

    bot = LocalBot()

    async def fake_answer(self, text, **kwargs):
        answers.append((self.chat.id, text, kwargs))

    async def fake_pre_answer(self, **kwargs):
        pre_answers.append((self.id, kwargs))

    async def safe_ack(_cb, *_args, **_kwargs):
        return None

    # Actual Aiogram models and application handlers; only transport I/O is fake.
    monkeypatch.setattr(Message, "answer", fake_answer)
    monkeypatch.setattr(Message, "bot", property(lambda _message: bot))
    monkeypatch.setattr(PreCheckoutQuery, "answer", fake_pre_answer)
    monkeypatch.setattr(payment_handler, "safe_answer_callback", safe_ack)
    monkeypatch.setattr(stars_invoice_transport, "_message_bot", lambda _message: bot)

    private = Chat(id=buyer.id, type="private")
    keyboard = Message(message_id=7, date=datetime.now(timezone.utc), chat=private,
                       from_user=bot_author, text="Пакет практик")
    cb = CallbackQuery(id="local-buy", from_user=buyer, chat_instance="local",
                       message=keyboard, data=("stars:gift:" if as_gift else "stars:buy:") + "practice_start_7")
    assert cb.message.from_user.id == bot_author.id != cb.from_user.id
    await payment_handler._send_stars_from_callback(cb, as_gift=as_gift)
    assert len(invoices) == 1
    invoice = invoices[0]
    order = parse_stars_payload(invoice["payload"])
    assert order.buyer_user_id == buyer.id
    assert order.is_gift is as_gift
    assert invoice["currency"] == "XTR" and "provider_token" not in invoice
    assert invoice["prices"][0].amount == order.amount_xtr
    assert order.invoice_reference
    assert answers[0][0] == buyer.id
    with db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_invoice_created'",
            (buyer.id,),
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM events WHERE user_id=? AND name='telegram_stars_invoice_created'",
            (bot_author.id,),
        ).fetchone()[0] == 0
        if as_gift:
            row = conn.execute("SELECT buyer_user_id,status FROM gift_claims WHERE gift_token=?",
                               (order.gift_token,)).fetchone()
            assert (int(row["buyer_user_id"]), row["status"]) == (buyer.id, "created")

    for name, actor in (("foreign", foreign), ("actual", buyer)):
        pre = PreCheckoutQuery(id=name, from_user=actor, currency="XTR",
                               total_amount=order.amount_xtr, invoice_payload=invoice["payload"])
        await payment_handler._pre_checkout(pre)
    assert pre_answers[0][0] == "foreign" and pre_answers[0][1]["ok"] is False
    assert pre_answers[1][0] == "actual" and pre_answers[1][1]["ok"] is True

    charge = "hermetic-callback-gift" if as_gift else "hermetic-callback-personal"
    successful = SuccessfulPayment(currency="XTR", total_amount=order.amount_xtr,
                                    invoice_payload=invoice["payload"], telegram_payment_charge_id=charge,
                                    provider_payment_charge_id="synthetic-provider")
    receipt = Message(message_id=8, date=datetime.now(timezone.utc), chat=private,
                      from_user=buyer, successful_payment=successful)
    await payment_handler._successful_payment(receipt)
    await payment_handler._successful_payment(receipt)
    with db() as conn:
        row = conn.execute("SELECT user_id,currency,amount,processing_status FROM payments WHERE telegram_charge_id=?",
                           (charge,)).fetchone()
        assert (int(row["user_id"]), row["currency"], int(row["amount"]), row["processing_status"]) == (
            buyer.id, "XTR", order.amount_xtr, "side_effects_done")
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE telegram_charge_id=?", (charge,)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE user_id=?", (bot_author.id,)).fetchone()[0] == 0
        stars_grants = conn.execute(
            "SELECT COUNT(*) FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?",
            (charge,),
        ).fetchone()[0]
        if as_gift:
            assert stars_grants == 0
            row = conn.execute("SELECT buyer_user_id,status FROM gift_claims WHERE gift_token=?",
                               (order.gift_token,)).fetchone()
            assert (int(row["buyer_user_id"]), row["status"]) == (buyer.id, "paid")
        else:
            assert stars_grants == 1
    if as_gift:
        assert get_wallet(buyer.id).available_tokens == 0
        recipient = register_user_entry(781092, platform="max", external_user_id="781092").user_id
        for _ in range(2):
            assert claim_gift_token(gift_token=order.gift_token, recipient_user_id=recipient, platform="max").ok
        assert not claim_gift_token(gift_token=order.gift_token, recipient_user_id=foreign.id, platform="vk").ok
        assert get_wallet(recipient).available_tokens == 7
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='gift_claim' AND provider_payment_id=?",
                                (order.gift_token,)).fetchone()[0] == 1
    else:
        assert get_wallet(buyer.id).available_tokens == 7
    assert all(chat_id == buyer.id for chat_id, _text, _kwargs in answers)


@pytest.mark.asyncio
@pytest.mark.parametrize("denial", ["bot_actor", "foreign_private", "group", "missing_actor"])
async def test_stars_callback_requires_human_in_own_private_chat(monkeypatch, denial):
    from datetime import datetime, timezone

    from aiogram.types import CallbackQuery, Chat, Message, User as TelegramUser
    from services.payments import stars_invoice_transport

    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    human = TelegramUser(id=781094, is_bot=False, first_name="Human")
    bot = TelegramUser(id=78199002, is_bot=True, first_name="Bot")
    answers = []

    async def fake_answer(self, text, **_kwargs):
        answers.append((self.chat.id, text))

    async def safe_ack(_cb, *_args, **_kwargs):
        return None

    def unexpected_invoice_transport(_message):
        raise AssertionError("Invalid callback must never reach provider transport")

    monkeypatch.setattr(Message, "answer", fake_answer)
    monkeypatch.setattr(payment_handler, "safe_answer_callback", safe_ack)
    monkeypatch.setattr(stars_invoice_transport, "_message_bot", unexpected_invoice_transport)
    chat_id = bot.id if denial == "bot_actor" else (781095 if denial == "foreign_private" else human.id)
    chat = Chat(id=-781094 if denial == "group" else chat_id,
                type="group" if denial == "group" else "private")
    keyboard = Message(message_id=9, date=datetime.now(timezone.utc), chat=chat, from_user=bot, text="Подарок")
    actor = bot if denial == "bot_actor" else human
    cb = (SimpleNamespace(message=keyboard, data="stars:gift:practice_start_7", from_user=None)
          if denial == "missing_actor" else CallbackQuery(id="deny", from_user=actor, chat_instance="local",
                     message=keyboard, data="stars:gift:practice_start_7"))
    await payment_handler._send_stars_from_callback(cb, as_gift=True)
    assert len(answers) == 1 and "Не удалось создать счёт" in answers[0][1]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gift_claims").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE name='telegram_stars_invoice_created'").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_stars_direct_message_compatibility_rejects_bot_sender_and_foreign_chat(monkeypatch):
    from datetime import datetime, timezone

    from aiogram.types import Chat, Message, User as TelegramUser
    from services.payments import stars_invoice_transport

    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    bot = TelegramUser(id=78199003, is_bot=True, first_name="Bot")
    human = TelegramUser(id=781096, is_bot=False, first_name="Human")

    def unexpected_transport(_message):
        raise AssertionError("No direct invoice for invalid sender/chat")

    monkeypatch.setattr(stars_invoice_transport, "_message_bot", unexpected_transport)
    for actor, chat_id in ((bot, bot.id), (human, 781097)):
        message = Message(message_id=10, date=datetime.now(timezone.utc),
                          chat=Chat(id=chat_id, type="private"), from_user=actor, text="invoice")
        with pytest.raises(telegram_stars.StarsPaymentError):
            await stars_invoice_transport.send_stars_invoice(message, package_id="practice_start_7", as_gift=True)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gift_claims").fetchone()[0] == 0


@pytest.fixture
def local_stars_checkout_transport(monkeypatch):
    from datetime import datetime, timezone

    from aiogram.types import CallbackQuery, Chat, Message, PreCheckoutQuery, User as TelegramUser
    from services.payments import stars_invoice_transport

    monkeypatch.setenv("TELEGRAM_STARS_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    invoices, answers, pre_answers = [], [], []

    class LocalBot:
        async def create_invoice_link(self, **kwargs):
            invoices.append(kwargs)
            return "https://t.me/$hermetic-linked-stars-invoice"

    async def fake_answer(self, text, **kwargs):
        answers.append((self.chat.id, text, kwargs))

    async def fake_pre_answer(self, **kwargs):
        pre_answers.append((self.id, kwargs))

    async def safe_ack(_cb, *_args, **_kwargs):
        return None

    monkeypatch.setattr(Message, "answer", fake_answer)
    monkeypatch.setattr(PreCheckoutQuery, "answer", fake_pre_answer)
    monkeypatch.setattr(payment_handler, "safe_answer_callback", safe_ack)
    monkeypatch.setattr(stars_invoice_transport, "_message_bot", lambda _message: LocalBot())

    async def checkout(payer_id, *, as_gift=False):
        payer = TelegramUser(id=payer_id, is_bot=False, first_name="Synthetic buyer")
        keyboard = Message(
            message_id=11, date=datetime.now(timezone.utc), chat=Chat(id=payer_id, type="private"),
            from_user=TelegramUser(id=78199004, is_bot=True, first_name="Synthetic bot"),
            text="Пакет практик",
        )
        cb = CallbackQuery(
            id="linked-buy", from_user=payer, chat_instance="local", message=keyboard,
            data=("stars:gift:" if as_gift else "stars:buy:") + "practice_start_7",
        )
        await payment_handler._send_stars_from_callback(cb, as_gift=as_gift)

    async def precheckout(payer_id, payload, event_id):
        payer = TelegramUser(id=payer_id, is_bot=False, first_name="Synthetic buyer")
        pre = PreCheckoutQuery(
            id=event_id, from_user=payer, currency="XTR",
            total_amount=parse_stars_payload(payload).amount_xtr, invoice_payload=payload,
        )
        await payment_handler._pre_checkout(pre)

    return SimpleNamespace(
        checkout=checkout, precheckout=precheckout, invoices=invoices,
        answers=answers, pre_answers=pre_answers,
    )


def _link_stars_payer_to_max_account(payer_id):
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry

    max_id = str(payer_id + 100)
    canonical_id = register_user_entry(int(max_id), platform="max", external_user_id=max_id).user_id
    token = issue_bridge_token(
        canonical_id, target_platform="telegram", created_from_platform="max",
        created_from_external_user_id=max_id,
    )
    entry = register_user_entry(
        payer_id, platform="telegram", external_user_id=str(payer_id), start_payload="bridge_" + token,
    )
    assert entry.linked_via_bridge and entry.user_id == canonical_id != payer_id
    return canonical_id


def _stars_identity_snapshot(payer_id):
    with db() as conn:
        row = conn.execute(
            "SELECT account_id,verified_at,link_source,last_seen_at FROM account_channel_identities "
            "WHERE platform='telegram' AND external_user_id=?", (str(payer_id),),
        ).fetchone()
    return tuple(row[index] for index in range(4))


@pytest.mark.asyncio
@pytest.mark.parametrize("as_gift", [False, True])
async def test_linked_stars_callback_cannot_create_detached_invoice(local_stars_checkout_transport, as_gift):
    payer_id = 781101
    canonical_id = _link_stars_payer_to_max_account(payer_id)
    before = _stars_identity_snapshot(payer_id)
    # register_user_entry mirrors the verified bridge into the legacy channel
    # table and its canonical row records legacy_mirror as the latest source.
    assert before[0] == canonical_id and before[1] and before[2] == "legacy_mirror"
    transport = local_stars_checkout_transport

    await transport.checkout(payer_id, as_gift=as_gift)

    assert not transport.invoices
    assert len(transport.answers) == 1
    assert transport.answers[0][0] == payer_id and "/paysupport" in transport.answers[0][1]
    assert _stars_identity_snapshot(payer_id) == before
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gift_claims").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM accounts WHERE account_id=?", (payer_id,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE name='telegram_stars_invoice_created'").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("as_gift", [False, True])
async def test_stars_pending_invoice_rechecks_link_before_precheckout(local_stars_checkout_transport, as_gift):
    payer_id = 781102
    transport = local_stars_checkout_transport
    # A legitimate legacy invoice can be offered before the Telegram identity
    # is linked. The provider has not charged the user at precheckout time.
    await transport.checkout(payer_id, as_gift=as_gift)
    assert len(transport.invoices) == 1
    payload = transport.invoices[0]["payload"]
    await transport.precheckout(payer_id, payload, "before-link")
    assert transport.pre_answers[-1][1]["ok"] is True

    canonical_id = _link_stars_payer_to_max_account(payer_id)
    before = _stars_identity_snapshot(payer_id)
    assert before[0] == canonical_id
    await transport.precheckout(payer_id, payload, "after-link")
    assert transport.pre_answers[-1][0] == "after-link"
    assert transport.pre_answers[-1][1]["ok"] is False
    assert "/paysupport" in transport.pre_answers[-1][1]["error_message"]
    assert _stars_identity_snapshot(payer_id) == before
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants").fetchone()[0] == 0
        if as_gift:
            row = conn.execute("SELECT buyer_user_id,status FROM gift_claims").fetchone()
            assert (int(row["buyer_user_id"]), row["status"]) == (payer_id, "created")


@pytest.mark.asyncio
@pytest.mark.parametrize("merged", [False, True])
async def test_stars_legacy_without_mapping_distinguishes_nonactive_account(local_stars_checkout_transport, merged):
    from services.accounts.identity import ensure_account

    payer_id = 781103
    transport = local_stars_checkout_transport
    if merged:
        ensure_account(payer_id, status="merged")
    with db() as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?",
            (str(payer_id),),
        ).fetchone()[0] == 0

    await transport.checkout(payer_id)
    if merged:
        assert not transport.invoices and "/paysupport" in transport.answers[-1][1]
        pending_payload = build_stars_payload(buyer_user_id=payer_id, package_id="practice_start_7")
        await transport.precheckout(payer_id, pending_payload, "merged-raw")
        assert transport.pre_answers[-1][1]["ok"] is False
    else:
        assert len(transport.invoices) == 1
        await transport.precheckout(payer_id, transport.invoices[0]["payload"], "genuine-legacy")
        assert transport.pre_answers[-1][1]["ok"] is True
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["db", "io", "snapshot", "programming"])
async def test_stars_identity_lookup_failure_cannot_create_or_approve_invoice(
    monkeypatch, local_stars_checkout_transport, failure,
):
    from services.accounts import identity as account_identity

    failure_types = {
        "db": sqlite3.OperationalError,
        "io": OSError,
        "snapshot": account_identity.AccountIdentitySnapshotUnavailable,
        "programming": RuntimeError,
    }

    def unavailable(*_args, **_kwargs):
        raise failure_types[failure]("synthetic identity lookup unavailable")

    monkeypatch.setattr(account_identity, "read_account_identity_binding", unavailable)
    payer_id = 781104
    transport = local_stars_checkout_transport
    pending_payload = build_stars_payload(buyer_user_id=payer_id, package_id="practice_start_7")
    if failure == "programming":
        # Do not mask an unexpected invariant/programming fault as ordinary
        # availability. No invoice or positive provider ACK can escape either.
        with pytest.raises(RuntimeError, match="synthetic identity lookup unavailable"):
            await transport.checkout(payer_id, as_gift=True)
        with pytest.raises(RuntimeError, match="synthetic identity lookup unavailable"):
            await transport.precheckout(payer_id, pending_payload, "lookup-unavailable")
        assert not transport.answers and not transport.pre_answers
    else:
        await transport.checkout(payer_id, as_gift=True)
        assert "Не удалось создать счёт" in transport.answers[-1][1]
        await transport.precheckout(payer_id, pending_payload, "lookup-unavailable")
        assert transport.pre_answers[-1][1]["ok"] is False
    assert not transport.invoices
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM gift_claims").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == 0
