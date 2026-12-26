from __future__ import annotations

import re

import pytest

from config.settings import settings
from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.events import log_runtime_event
from services.funnel_analytics import direct_entry_breakdown
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.messenger.entrypoints import register_user_entry


@pytest.fixture
def direct_settings(monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-for-direct-signature")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot")
    monkeypatch.setattr(settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "0")
    monkeypatch.delenv("GROWTH_CLICK_BASE_URL", raising=False)


def _entry(platform, user_id, campaign):
    uid = int(register_user_entry(user_id, platform=platform, external_user_id=str(user_id)).user_id)
    link = create_ad_link("organic", campaign=campaign, creative="one", dimensions={"campaign_id": campaign})
    prompt = growth.handle_direct_measurement_entry(uid, platform=platform, payload="acq_"+link["payload"])
    token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt).group(1)
    assert "включён" in growth.handle_direct_measurement_entry(uid, platform=platform, payload=token)
    return uid


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_unmeasured_return_does_not_permanently_poison_direct_cohort(channel, direct_settings):
    uid = _entry(channel, 843771, "first")
    log_runtime_event(uid, event_type="audio_listened", source=channel,
                      payload={"sequence_key": "demo", "source": "manual_confirmed"})
    assert run_event_conversion_bridge_once().inserted == 2
    # Ordinary return is intentionally outside bridge selection. Later unmeasured
    # actions must neither poison old direct reports nor claim the old receipt.
    log_runtime_event(uid, event_type="funnel_start_command", source=channel, payload={"platform": channel})
    log_runtime_event(uid, event_type="sub_menu_open", source=channel, payload={})
    assert run_event_conversion_bridge_once().processed == 1
    assert run_event_conversion_bridge_once().processed == 0
    report = direct_entry_breakdown()
    assert report["complete"]
    assert report["bridge_pending"] == 0
    assert report["platforms"][channel] == {"starts": 1, "demo_ack": 1, "tariff_open": 0, "paid": 0}


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_direct_projection_alone_is_not_payment_or_listener_proof(channel, direct_settings):
    uid = _entry(channel, 843772, "first")
    log_runtime_event(uid, event_type="sub_menu_open", source=channel, payload={})
    assert run_event_conversion_bridge_once().inserted == 2
    with db() as conn:
        # Simulate stale/imported projection whose event was reclassified. The
        # report must not count it as a different outcome or valid payment.
        conn.execute("UPDATE growth_conversion_outbox SET conversion_type='payment_success' "
                     "WHERE conversion_type='tariff_open' AND user_id=?", (uid,))
        conn.commit()
    report = direct_entry_breakdown()
    assert report["platforms"][channel]["paid"] == 0
    assert not report["complete"]


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_new_receipt_and_foreign_events_do_not_use_old_direct_cohort(channel, direct_settings):
    uid = _entry(channel, 843773, "first")
    log_runtime_event(uid, event_type="audio_listened", source=channel,
                      payload={"sequence_key": "demo", "source": "manual_confirmed"})
    run_event_conversion_bridge_once()
    assert _entry(channel, 843773, "second") == uid
    other = "vk" if channel == "telegram" else "telegram"
    log_runtime_event(uid, event_type="sub_menu_open", source=other, payload={})
    log_runtime_event(uid, event_type="sub_menu_open", source=channel, payload={})
    # Opening another registered link explicitly resets prior consent before
    # confirmation. Only the second receipt's canonical work is pending.
    pending = direct_entry_breakdown()
    assert pending["bridge_pending"] == 1
    assert pending["evidence_conflicts"] == 0
    run_event_conversion_bridge_once()
    report = direct_entry_breakdown()
    assert report["complete"]
    groups = {g["campaign_id"]: g for g in report["groups"]}
    assert "first" not in groups  # explicit decline is a privacy veto
    assert report["platforms"][channel]["starts"] == 1
    assert groups["second"]["demo_ack"] == 0 and groups["second"]["tariff_open"] == 1
    growth.withdraw_local_measurement(uid, platform=other)
    assert direct_entry_breakdown()["platforms"][channel]["starts"] == 0


def test_legacy_demo_is_pending_only_for_matching_receipt(direct_settings):
    uid = _entry("telegram", 843774, "legacy")
    run_event_conversion_bridge_once()
    log_runtime_event(uid, event_type="demo_ack", source="telegram", payload={})
    assert direct_entry_breakdown()["bridge_pending"] == 1
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()["platforms"]["telegram"]["demo_ack"] == 1
    assert direct_entry_breakdown()["complete"]


def test_stars_payment_readback_requires_actual_completed_grant_and_exact_invoice(direct_settings, monkeypatch):
    from services.payments import telegram_stars as stars

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    buyer = _entry("telegram", 843775, "stars")
    payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    stars.reserve_invoice_measurement(order)
    payment = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                   currency="XTR", telegram_charge_id="synthetic-native-proof-stars")
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()["platforms"]["telegram"]["paid"] == 1
    assert direct_entry_breakdown()["complete"]
    with db() as conn:
        conn.execute("UPDATE payments SET amount=amount+1 WHERE telegram_charge_id=?", (payment["telegram_charge_id"],))
        conn.commit()
    assert direct_entry_breakdown()["platforms"]["telegram"]["paid"] == 0
    assert direct_entry_breakdown()["evidence_conflicts"] == 1


@pytest.mark.parametrize("channel", ["vk", "max", "telegram"])
def test_yookassa_direct_payment_after_verified_reconciliation(channel, direct_settings, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.payments import verified_reconciliation
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote

    buyer = _entry(channel, 843776, "rub")
    quote = CheckoutQuote("quote-direct-proof", buyer, "practice_start_7", 12300, "RUB", channel, "")
    assert reserve_checkout_quote(quote)
    metadata = {"quote_version": "1", "intent_id": quote.intent_id, "kind": "tokens", "user_id": str(buyer),
                "external_user_id": str(buyer), "package_id": quote.package_id, "source": channel}
    provider = {"id": "synthetic-direct-proof-rub", "status": "succeeded", "paid": True, "amount":
                {"value": "123.00", "currency": "RUB"}, "metadata": metadata}
    assert bind_checkout_payment(quote, provider)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=?", ((now-timedelta(seconds=10)).isoformat(), buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(), quote.intent_id))
        conn.commit()
    # Only external transport is synthetic; real quote, reconciliation, grants,
    # conversion projection and readback are exercised on isolated SQLite.
    monkeypatch.setattr(verified_reconciliation, "verify_yookassa_webhook_with_provider", lambda _: provider)
    webhook = {"event": "payment.succeeded", "object": provider}
    result = verified_reconciliation.record_verified_yookassa_webhook(webhook)
    assert result.ok and result.side_effects_done and result.processing_status == "side_effects_done"
    assert verified_reconciliation.record_verified_yookassa_webhook(webhook).side_effects_done
    run_event_conversion_bridge_once()
    report = direct_entry_breakdown()
    assert report["platforms"][channel]["paid"] == 1
    assert report["complete"]
    with db() as conn:
        conn.execute("UPDATE yookassa_checkout_quotes SET source=? WHERE intent_id=?",
                     ("telegram" if channel != "telegram" else "vk", quote.intent_id))
        conn.commit()
    assert direct_entry_breakdown()["platforms"][channel]["paid"] == 0
    assert direct_entry_breakdown()["evidence_conflicts"] == 1


def test_processed_marker_without_projection_is_not_complete(direct_settings):
    uid = _entry("telegram", 843777, "missing")
    log_runtime_event(uid, event_type="sub_menu_open", source="telegram", payload={})
    run_event_conversion_bridge_once()
    with db() as conn:
        conn.execute("DELETE FROM growth_conversion_outbox WHERE user_id=? AND conversion_type='tariff_open'", (uid,))
        conn.commit()
    report = direct_entry_breakdown()
    assert report["bridge_pending"] == 0 and report["evidence_conflicts"] == 1
    assert report["platforms"]["telegram"]["tariff_open"] == 0 and not report["complete"]


@pytest.mark.asyncio
async def test_real_native_owner_reports_keep_site_and_direct_separate(direct_settings, monkeypatch):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    from services.funnel_analytics import measured_entry_breakdown
    from services.messenger import admin_growth_budget
    from services.messenger.bridge import issue_bridge_token
    from services.roles import ROLE_ADMIN, grant_role

    def no_provider_calls(*args, **kwargs):
        raise AssertionError("owner report must not contact a provider")

    monkeypatch.setattr("requests.post", no_provider_calls)
    monkeypatch.setattr("requests.get", no_provider_calls)
    _entry("telegram", 843778, "without-site")
    for channel, uid in (("vk", 843779), ("max", 843780)):
        _entry(channel, uid, "without-site")
    site = create_ad_link("organic", campaign="site-only", creative="one")
    visitor = int(register_user_entry(843781, platform="telegram", external_user_id="843781").user_id)
    ticket = growth.issue_measurement_ticket(site["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(visitor, platform="telegram", token=ticket)
    run_event_conversion_bridge_once()
    assert measured_entry_breakdown()["telegram"] == {"choices": 1, "starts": 1}
    assert direct_entry_breakdown()["platforms"]["telegram"]["starts"] == 1
    actor = 843782
    register_user_entry(actor, platform="telegram", external_user_id=str(actor))
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, GROWTH_AD_BUDGET_PERMISSION, True)
    mount = AsyncMock()
    monkeypatch.setattr(Message, "answer", mount)
    message = Message(message_id=7, date=datetime.now(timezone.utc), chat=Chat(id=actor, type="private"),
                      from_user=User(id=actor, is_bot=False, first_name="fixture"), text="/adfunding autopilot")
    await ad_funding_cmd(message)
    tg_text = "\n".join(call.args[0] for call in mount.await_args_list)
    assert "Прямой вход в боты" in tg_text and "TELEGRAM: входы 1" in tg_text
    for channel, external in (("vk", actor+3), ("max", actor+4)):
        bridge = issue_bridge_token(actor, target_platform=channel, created_from_platform="telegram",
                                    created_from_external_user_id=str(actor))
        register_user_entry(external, platform=channel, external_user_id=str(external), start_payload="bridge_"+bridge)
        text = "/adfunding autopilot"
        payload = ({"object": {"message": {"from_id": external, "peer_id": external, "text": text}}}
                   if channel == "vk" else {"message": {"sender": {"user_id": external},
                    "recipient": {"chat_type": "dialog"}, "body": {"text": text}}})
        actual, pages = admin_growth_budget.handle_native_budget_command(
            platform=channel, payload=payload, extracted={"external_user_id": str(external)}, text=text)
        assert actual == actor
        report = "\n".join(page.text for page in pages)
        assert "Прямой вход в боты" in report and f"{channel.upper()}: входы 1" in report
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0] == 0


def test_foreign_legacy_demo_source_is_not_telegram_progress(direct_settings):
    uid = _entry("telegram", 843783, "legacy-foreign")
    run_event_conversion_bridge_once()
    log_runtime_event(uid, event_type="demo_ack", source="vk", payload={})
    assert direct_entry_breakdown()["bridge_pending"] == 0
    run_event_conversion_bridge_once()
    report = direct_entry_breakdown()
    assert report["complete"]
    assert report["platforms"]["telegram"]["demo_ack"] == 0
