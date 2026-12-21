from __future__ import annotations

from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from runtime import payment_http
from services.payments.checkout_intent import sign_checkout_intent


def _request(*, source: str, user_id: str, package_id: str, intent: str = "") -> web.Request:
    query = {
        "source": source,
        "user_id": user_id,
        "external_user_id": user_id,
        "kind": "tokens",
        "package_id": package_id,
    }
    if intent:
        query["intent"] = intent
    return make_mocked_request("GET", f"/pay/yookassa?{urlencode(query)}")


def _assert_sanitized_intent_error(response: web.Response, *, hidden_reason: str) -> None:
    assert response.status == 403
    assert "CHECKOUT_INTENT_INVALID" in response.text
    assert hidden_reason not in response.text
    assert "CheckoutIntentError" not in response.text


@pytest.mark.asyncio
async def test_valid_source_bound_checkout_reaches_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "dev")
    intent = sign_checkout_intent(
        user_id=123,
        package_id="practice_start_7",
        source="vk",
    )
    calls: list[dict[str, object]] = []

    def fake_checkout(**kwargs: object) -> str:
        calls.append(dict(kwargs))
        return "https://provider.example/confirmation"

    monkeypatch.setattr(payment_http, "_create_yookassa_payment", fake_checkout)
    with pytest.raises(web.HTTPFound) as redirect:
        await payment_http.pay_yookassa_web(
            _request(
                source="vk",
                user_id="123",
                package_id="practice_start_7",
                intent=intent,
            )
        )

    assert redirect.value.location == "https://provider.example/confirmation"
    assert len(calls) == 1
    assert calls[0]["source"] == "vk"
    assert calls[0]["user_id"] == "123"
    assert calls[0]["package_id"] == "practice_start_7"
    assert calls[0]["quoted_package"] == payment_http.package_by_id("practice_start_7")


@pytest.mark.asyncio
async def test_query_source_cannot_override_signed_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "dev")
    intent = sign_checkout_intent(
        user_id=123,
        package_id="practice_start_7",
        source="vk",
    )
    monkeypatch.setattr(
        payment_http,
        "_create_yookassa_payment",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("tampered checkout must not reach provider")
        ),
    )

    response = await payment_http.pay_yookassa_web(
        _request(
            source="max",
            user_id="123",
            package_id="practice_start_7",
            intent=intent,
        )
    )

    _assert_sanitized_intent_error(response, hidden_reason="source_mismatch")


@pytest.mark.asyncio
async def test_query_package_cannot_override_signed_package(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "dev")
    intent = sign_checkout_intent(
        user_id=123,
        package_id="practice_start_7",
        source="vk",
    )
    monkeypatch.setattr(
        payment_http,
        "_create_yookassa_payment",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("tampered checkout must not reach provider")
        ),
    )

    response = await payment_http.pay_yookassa_web(
        _request(
            source="vk",
            user_id="123",
            package_id="practice_60",
            intent=intent,
        )
    )

    _assert_sanitized_intent_error(response, hidden_reason="package_id_mismatch")


@pytest.mark.asyncio
async def test_unsigned_checkout_is_rejected_in_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("PAYMENT_CHECKOUT_SIGNING_KEY", "test-only-signing-key")
    monkeypatch.delenv("PAYMENT_CHECKOUT_INTENT_REQUIRED", raising=False)
    monkeypatch.delenv("ALLOW_UNSIGNED_PAYMENT_CHECKOUT_IN_PROD", raising=False)
    monkeypatch.setattr(
        payment_http,
        "_create_yookassa_payment",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("unsigned checkout must not reach provider")
        ),
    )

    response = await payment_http.pay_yookassa_web(
        _request(source="vk", user_id="123", package_id="practice_start_7")
    )

    _assert_sanitized_intent_error(response, hidden_reason="missing_checkout_intent")


@pytest.mark.asyncio
async def test_paid_invoices_keep_the_old_price_and_new_checkouts_use_the_new_price(monkeypatch):
    import json
    from io import BytesIO

    from services.db import db
    from services.payments import verified_reconciliation, yookassa_checkout
    from services.practice_package_prices import change_price, current_price

    monkeypatch.setenv("YOOKASSA_SHOP_ID", "test-shop")
    monkeypatch.setenv("YOOKASSA_SECRET_KEY", "not-a-real-credential")
    package_id = "practice_start_7"
    user_id = "81045"
    package = payment_http.package_by_id(package_id)
    payments = {}

    def provider_create(request, timeout):
        data = json.loads(request.data)
        payment_id = f"mock-price-{len(payments) + 1}"
        with db() as conn:
            quote = conn.execute(
                "SELECT amount_minor FROM yookassa_checkout_quotes WHERE intent_id=?",
                (data["metadata"]["intent_id"],),
            ).fetchone()
        assert quote[0] == int(data["amount"]["value"].split(".")[0]) * 100
        assert data["receipt"]["items"][0]["amount"] == data["amount"]
        payments[payment_id] = {
            "id": payment_id, "status": "succeeded", "amount": data["amount"], "metadata": data["metadata"],
            "confirmation": {"confirmation_url": f"https://pay.example/{payment_id}"},
        }
        return BytesIO(json.dumps(payments[payment_id]).encode())

    monkeypatch.setattr(yookassa_checkout.urllib.request, "urlopen", provider_create)

    async def open_invoice(price, expected_id):
        intent = sign_checkout_intent(
            user_id=user_id, package_id=package_id, source="vk", amount_minor=price * 100,
        )
        with pytest.raises(web.HTTPFound) as redirect:
            await payment_http.pay_yookassa_web(
                _request(source="vk", user_id=user_id, package_id=package_id, intent=intent),
            )
        assert redirect.value.location == f"https://pay.example/{expected_id}"
        return intent

    old_intent = await open_invoice(package.price_rub, "mock-price-1")
    previous_price = current_price(package_id)
    assert change_price(
        package_id, expected=previous_price, rub=previous_price.rub + 500,
        xtr=previous_price.xtr, changed_by=81045,
    )
    higher = payment_http.package_by_id(package_id)
    assert higher.price_rub == package.price_rub + 500
    stale = await payment_http.pay_yookassa_web(
        _request(source="vk", user_id=user_id, package_id=package_id, intent=old_intent),
    )
    assert stale.status == 409 and "Цена пакета изменилась" in stale.text
    assert len(payments) == 1
    await open_invoice(higher.price_rub, "mock-price-2")

    provider_object = dict(payments["mock-price-1"])
    monkeypatch.setattr(
        verified_reconciliation, "verify_yookassa_webhook_with_provider", lambda _: provider_object,
    )
    notification = {"event": "payment.succeeded", "object": {"id": "mock-price-1"}}
    original_amount = provider_object["amount"]
    original_metadata = provider_object["metadata"]
    for field, untrusted in (
        ("amount", {**original_amount, "value": f"{higher.price_rub}.00"}),
        ("amount", {**original_amount, "currency": "XTR"}),
        ("metadata", {**original_metadata, "package_id": "practice_60"}),
        ("metadata", {**original_metadata, "user_id": "81046"}),
        ("metadata", {**original_metadata, "gift_token": "unrelated"}),
        ("id", "unexpected-provider-id"),
    ):
        old = provider_object[field]
        provider_object[field] = untrusted
        rejected = verified_reconciliation.record_verified_yookassa_webhook(notification)
        assert not rejected.side_effects_done and rejected.problem == "checkout_quote_mismatch"
        provider_object[field] = old

    for expected in payments.values():
        provider_object = expected
        notification["object"]["id"] = expected["id"]
        assert verified_reconciliation.record_verified_yookassa_webhook(notification).side_effects_done
        assert verified_reconciliation.record_verified_yookassa_webhook(notification).side_effects_done
    with db() as conn:
        balance = conn.execute("SELECT available_tokens FROM practice_wallets WHERE user_id=?", (user_id,)).fetchone()
        assert balance[0] == 2 * package.tokens
        rows = conn.execute("SELECT amount FROM payments WHERE user_id=? ORDER BY amount", (user_id,)).fetchall()
        assert [row[0] for row in rows] == [package.price_rub * 100, higher.price_rub * 100]


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["vk", "max"])
async def test_messenger_reopens_catalog_when_checkout_price_changes(source, monkeypatch):
    from urllib.parse import urlsplit

    from aiohttp.test_utils import TestClient, TestServer

    from services.messenger.package_payment_ui import package_payment_links
    from services.practice_package_prices import change_price, current_price

    user_id = 81046
    package_id = "practice_start_7"
    calls = []

    def provider(**checkout):
        calls.append(checkout)
        return "https://provider.example/confirmation"

    monkeypatch.setattr(payment_http, "_create_yookassa_payment", provider)

    def shown_link():
        return next(x for x in package_payment_links(user_id=user_id, platform=source)
                    if x.package_id == package_id)

    app = web.Application()
    app.router.add_get("/pay/yookassa", payment_http.pay_yookassa_web)

    async def open_link(client, link):
        url = urlsplit(link.url)
        return await client.get(f"{url.path}?{url.query}", allow_redirects=False)

    async with TestClient(TestServer(app)) as client:
        before = shown_link()
        previous = current_price(package_id)
        assert before.price_rub == previous.rub
        assert change_price(package_id, expected=previous, rub=previous.rub + 500,
                            xtr=1500, changed_by=user_id)
        async with await open_link(client, before) as outdated:
            assert outdated.status == 409
            assert outdated.headers["Cache-Control"] == "no-store"
            body = await outdated.text()
            assert "Тарифы" in body and "Платёж не создан" in body
            assert "amount_minor_mismatch" not in body
        assert calls == []
        after = shown_link()
        assert after.price_rub == previous.rub + 500
        async with await open_link(client, after) as fresh:
            assert fresh.status == 302
            assert fresh.headers["Location"] == "https://provider.example/confirmation"
        assert len(calls) == 1
        assert calls[0]["quoted_package"].price_rub == after.price_rub
