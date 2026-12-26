from __future__ import annotations
import pytest

from services.db import db
from services.growth_conversion_hub import build_conversion_hub_report, conversion_hub_snapshot, enqueue_conversion_dry_run
from test_growth_direct_evidence_readback import direct_settings  # noqa:F401


def test_prepared_payment_projection_is_diagnostic_not_canonical_purchase():
    preview = enqueue_conversion_dry_run(conversion_type="payment_success", source_platform="yookassa",
        source_event="payment.succeeded", external_event_id="synthetic-hub-phantom", user_id=853301, amount_minor=12300)
    assert preview.inserted
    report = conversion_hub_snapshot("all")
    assert report["counts"]["payment_success"] == 1
    assert report["canonical_fulfilled"]["evidence_available"]
    assert report["canonical_fulfilled"]["providers"]["yookassa"]["products"] == 0
    text = build_conversion_hub_report("all")
    assert "Подготовленные строки — диагностика, не покупки" in text
    assert "YooKassa: пакеты 0, подарки 0" in text
    assert "synthetic-hub-phantom" not in text and "853301" not in text
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE external_event_id='synthetic-hub-phantom'").fetchone()[0] == 1


def test_canonical_fulfillment_refund_and_withdrawal_are_independent_from_preparations(direct_settings, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from growth_payment_fixture import fulfill_bound_quote
    from services import growth_click_tracking as growth
    from services.admin_ad_links import create_ad_link
    from services.gift_claims import create_gift_checkout_token
    from services.payments.reconciliation import record_yookassa_webhook
    from services.payments import telegram_stars as stars
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
    from services.payments.yookassa_refunds import record_yookassa_refund
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.funnel_analytics import direct_entry_breakdown
    from test_growth_direct_diagnosis import _direct_receipt

    buyer = 853302
    quote = CheckoutQuote("hub-product", buyer, "practice_start_7", 12300, "RUB", "max", "")
    assert reserve_checkout_quote(quote)
    assert bind_checkout_payment(quote, {"id":"hub-real-product", "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id, "user_id":str(buyer), "external_user_id":str(buyer),
                    "kind":"tokens", "source":"max", "package_id":quote.package_id, "quote_version":"1"}})
    assert fulfill_bound_quote(quote, "hub-real-product").inserted
    assert not fulfill_bound_quote(quote, "hub-real-product").inserted
    # Real canonical gift owner; no conversion preparation required to prove
    # this gross fulfilled purchase.
    gift = create_gift_checkout_token(buyer_user_id=buyer, package_id="practice_start_7", source_platform="max")
    obj = {"id":"hub-real-gift", "status":"succeeded", "amount":{"value":"2499.00","currency":"RUB"},
           "metadata":{"project":"metrotherapy", "kind":"tokens", "user_id":str(buyer), "external_user_id":str(buyer),
                       "source":"max", "package_id":"practice_start_7", "gift_token":gift}}
    assert record_yookassa_webhook({"event":"payment.succeeded", "object":obj}).side_effects_done
    refund = {"event":"refund.succeeded", "object":{"id":"hub-refund", "status":"succeeded",
              "payment_id":"hub-real-product", "amount":{"value":"123.00","currency":"RUB"}}}
    assert record_yookassa_refund(refund).processing_status == "refunded"
    assert record_yookassa_refund(refund).processing_status == "refunded"

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    tg = _direct_receipt(create_ad_link("organic", campaign="hub-stars", creative="one"),
                         "telegram", 853303, now-timedelta(hours=48))
    payload = stars.build_stars_payload(buyer_user_id=tg, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    stars.reserve_invoice_measurement(order)
    payment = dict(user_id=tg,payload=payload,total_amount=order.amount_xtr,currency="XTR",telegram_charge_id="hub-real-stars")
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()["platforms"]["telegram"]["paid"] == 1
    growth.withdraw_local_measurement(tg, platform="telegram")
    assert direct_entry_breakdown()["platforms"]["telegram"]["paid"] == 0
    report = conversion_hub_snapshot("all")
    money = report["canonical_fulfilled"]
    assert money["evidence_available"] and money["unverified_count"] == 0
    rub = money["providers"]["yookassa"]
    assert (rub["products"],rub["gifts"],rub["with_confirmed_refund"],rub["fully_refunded"],rub["refund_review"]) == (1,1,1,1,0)
    assert money["providers"]["telegram_stars"]["products"] == 1
    # The gift and refund do not invent or erase any prepared data.
    assert report["counts"].get("gift_paid", 0) == 0
    text = build_conversion_hub_report("all")
    assert "YooKassa: пакеты 1, подарки 1" in text and "Telegram Stars: пакеты 1, подарки 0" in text
    assert all(secret not in text for secret in (gift, "hub-real-product", "hub-real-stars", "853303"))


def _legacy_product(buyer, charge):
    from services.payments.reconciliation import record_yookassa_webhook

    return record_yookassa_webhook({"event":"payment.succeeded", "object":{"id":charge, "status":"succeeded",
        "amount":{"value":"2499.00","currency":"RUB"}, "metadata":{"project":"metrotherapy","kind":"tokens",
        "user_id":str(buyer), "external_user_id":str(buyer),"source":"telegram","package_id":"practice_start_7"}}})


def test_ambiguous_duplicate_provider_identity_is_not_canonical_paid():
    assert _legacy_product(853304, "duplicate-proof").side_effects_done
    with db() as conn:
        conn.execute("""INSERT INTO payments(user_id,telegram_charge_id,provider_charge_id,amount,currency,
                     provider_status,processing_status,created_at,granted_at_utc,side_effects_done_at_utc)
                     SELECT user_id,'legacy-other-id',provider_charge_id,amount,currency,
                     provider_status,processing_status,created_at,granted_at_utc,side_effects_done_at_utc
                     FROM payments WHERE provider_charge_id=?""", ("duplicate-proof",))
        conn.commit()
    report = conversion_hub_snapshot("all")["canonical_fulfilled"]
    assert report["providers"]["yookassa"]["products"] == 0
    assert report["unverified_count"] == 2


def test_canonical_counts_unknown_for_invalid_period():
    from services.growth_unit_economics import read_fulfilled_counts_in_conn
    with db() as conn:
        report = read_fulfilled_counts_in_conn(conn, start="unknown-time")
    assert not report["evidence_available"]
    assert report["unverified_count"] is None and report["providers"]["yookassa"]["products"] is None


async def _native_report_fixture(monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.admin_permissions import set_perm
    from services.messenger import admin_growth_budget
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from services.roles import ROLE_ADMIN, grant_role

    def no_provider_calls(*args, **kwargs):
        raise AssertionError("conversion hub is read-only local")

    monkeypatch.setattr("requests.post", no_provider_calls)
    monkeypatch.setattr("requests.get", no_provider_calls)
    actor = 853305
    register_user_entry(actor, platform="telegram", external_user_id=str(actor))
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:growth:autopilot", True)
    assert _legacy_product(853306, "native-hub-money").side_effects_done
    text = "/adfunding conversion-hub all"
    mount = AsyncMock()
    monkeypatch.setattr(Message, "answer", mount)
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=actor, type="private"),
                      from_user=User(id=actor,is_bot=False,first_name="fixture"), text=text)
    await ad_funding_cmd(message)
    tg_text = "\n".join(call.args[0] for call in mount.await_args_list)
    assert "Всего подготовлено локально: 0" in tg_text and "YooKassa: пакеты 1, подарки 0" in tg_text
    for channel, external in (("vk", actor+3), ("max", actor+4)):
        bridge = issue_bridge_token(actor, target_platform=channel, created_from_platform="telegram",
                                    created_from_external_user_id=str(actor))
        register_user_entry(external, platform=channel, external_user_id=str(external), start_payload="bridge_"+bridge)
        payload = ({"object": {"message": {"from_id": external, "peer_id": external, "text": text}}}
                   if channel == "vk" else {"message": {"sender": {"user_id": external},
                    "recipient": {"chat_type": "dialog"}, "body": {"text": text}}})
        actual, pages = admin_growth_budget.handle_native_budget_command(
            platform=channel, payload=payload, extracted={"external_user_id": str(external)}, text=text)
        assert actual == actor
        report = "\n".join(page.text for page in pages)
        assert "Всего подготовлено локально: 0" in report and "YooKassa: пакеты 1, подарки 0" in report
        assert "native-hub-money" not in report and "853306" not in report




@pytest.mark.asyncio
async def test_real_native_private_conversion_hub_separates_canonical_money_all_three(direct_settings, monkeypatch):
    await _native_report_fixture(monkeypatch)


def test_partial_refund_and_unresolved_refund_are_not_same_fact():
    from services.payments.yookassa_refunds import record_yookassa_refund

    assert _legacy_product(853307, "hub-partial").side_effects_done
    refund = {"event":"refund.succeeded","object":{"id":"hub-partial-ref","status":"succeeded",
              "payment_id":"hub-partial","amount":{"value":"499.00","currency":"RUB"}}}
    assert record_yookassa_refund(refund).processing_status == "refund_partial_recorded"
    rub = conversion_hub_snapshot("all")["canonical_fulfilled"]["providers"]["yookassa"]
    assert (rub["products"],rub["with_confirmed_refund"],rub["fully_refunded"],rub["refund_review"]) == (1,1,0,0)
    # Contradictory isolated refund evidence must remain unknown, not zero.
    with db() as conn:
        conn.execute("UPDATE yookassa_refunds SET user_id=? WHERE refund_id=?", (853308,"hub-partial-ref"))
    rub = conversion_hub_snapshot("all")["canonical_fulfilled"]["providers"]["yookassa"]
    assert (rub["products"],rub["with_confirmed_refund"],rub["fully_refunded"],rub["refund_review"]) == (1,0,0,1)


def test_native_conversion_report_rechecks_revoked_permission(monkeypatch):
    from services import growth_conversion_runtime_report as reports
    from services.roles import grant_role, revoke_role

    actor = 853309
    grant_role(actor, "marketing")
    def revoked(period):
        revoke_role(actor, "marketing")
        return "private aggregate"
    monkeypatch.setattr(reports, "build_growth_conversion_runtime_report", revoked)
    with pytest.raises(PermissionError):
        reports.build_owner_conversion_hub_report("all", staff_id=actor)
