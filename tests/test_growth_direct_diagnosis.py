from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest

from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.events import log_runtime_event
from services.growth_autopilot import build_growth_autopilot_snapshot
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.messenger.entrypoints import register_user_entry
from test_growth_direct_evidence_readback import direct_settings  # noqa:F401 - canonical fixture


def _direct_receipt(link, channel, external, start, *, demo_age=None, tariff_age=None):
    uid = int(register_user_entry(external, platform=channel, external_user_id=str(external)).user_id)
    prompt = growth.handle_direct_measurement_entry(uid, platform=channel, payload="acq_"+link["payload"])
    token = re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", prompt).group(1)
    assert "включён" in growth.handle_direct_measurement_entry(uid, platform=channel, payload=token)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=?", (start.isoformat(), uid))
        conn.commit()
    for name, age, metadata in (
        ("audio_listened", demo_age, {"sequence_key": "demo", "source": "manual_confirmed"}),
        ("sub_menu_open", tariff_age, {}),
    ):
        if age is not None:
            log_runtime_event(uid, event_type=name, source=channel, payload=metadata)
            with db() as conn:
                conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name=?",
                             ((start+timedelta(hours=age)).isoformat(), uid, name))
                conn.commit()
    return uid


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_direct_only_mature_cohort_supports_local_diagnosis(channel, direct_settings, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: now)
    link = create_ad_link("organic", campaign="direct-only", creative="one")
    for offset in range(20):
        _direct_receipt(link, channel, 853000+offset, now-timedelta(hours=48),
                        demo_age=23 if offset == 0 else 25 if offset < 11 else None,
                        tariff_age=24 if offset == 0 else None)
    _direct_receipt(link, channel, 853021, now-timedelta(hours=5), demo_age=1)
    run_event_conversion_bridge_once(batch_size=500)
    snapshot = build_growth_autopilot_snapshot("week")
    assert snapshot["verified_acquisition"]["choices"] == 0
    assert snapshot["direct_entry"]["platforms"][channel]["starts"] == 21
    kinds = {rec["kind"] for rec in snapshot["recommendations"]}
    assert "direct_demo_confirmation_review" in kinds
    mature = snapshot["direct_entry"]["maturity"]
    assert mature["horizon_hours"] == 24 and mature["pending_starts"] == 1
    item, = mature["items"]
    assert item["mature_starts"] == 20
    assert item["mature_demo_ack"] == item["mature_tariff_open"] == 1
    assert item["mature_paid"] == 0 and item["verified_ad_spend_minor"] is None
    assert item["cac_minor"] is None
    assert snapshot["funnel"]["verified_choice_to_start_pct"] is None


def test_maturity_keeps_distinct_registered_links_and_168h_window(direct_settings):
    from services.funnel_analytics import direct_entry_breakdown

    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = create_ad_link("organic", campaign="same-label", creative="same")
    second = create_ad_link("organic", campaign="same-label", creative="same")
    _direct_receipt(first, "vk", 853100, now-timedelta(hours=192), demo_age=25, tariff_age=168)
    _direct_receipt(second, "vk", 853101, now-timedelta(hours=192), demo_age=169)
    run_event_conversion_bridge_once()
    report = direct_entry_breakdown(now=now)
    for window in (report["maturity"], report["maturity_168h"]):
        assert window["complete"] and window["mature_starts"] == 2 and window["pending_starts"] == 0
        assert {item["registered_link_id"] for item in window["items"]} == {str(first["id"]), str(second["id"])}
    first_24, second_24 = report["maturity"]["items"]
    first_168, second_168 = report["maturity_168h"]["items"]
    assert first_24["mature_demo_ack"] == second_24["mature_demo_ack"] == 0
    assert first_168["mature_demo_ack"] == first_168["mature_tariff_open"] == 1
    assert second_168["mature_demo_ack"] == 0


def test_paid_window_uses_canonical_completion_not_projection_time(direct_settings, monkeypatch):
    from services import growth_conversion_hub
    from services.funnel_analytics import direct_entry_breakdown
    from services.payments import telegram_stars as stars

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now-timedelta(hours=192)
    link = create_ad_link("organic", campaign="paid-window", creative="one")
    buyer = _direct_receipt(link, "telegram", 853102, start)
    # Execute two real local fulfilled purchases; both belong to one direct
    # start. Their canonical completion is outside 24h but inside 168h.
    for offset in range(2):
        invoice_at = start+timedelta(hours=1+offset)
        paid_at = start+timedelta(hours=25+offset)
        monkeypatch.setattr(growth_conversion_hub, "_utc_now", lambda: invoice_at)
        monkeypatch.setattr("services.events._now_utc_iso", lambda: invoice_at.isoformat())
        payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
        order = stars.parse_stars_payload(payload)
        stars.reserve_invoice_measurement(order)
        monkeypatch.setattr(stars, "_utc_iso", lambda: paid_at.isoformat())
        args = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                    currency="XTR", telegram_charge_id=f"fixed-window-synthetic-{offset}")
        assert stars.record_successful_stars_payment(**args).completed
        assert stars.record_successful_stars_payment(**args).duplicate
    run_event_conversion_bridge_once()
    # Projection occurrence time could be old during replay/backfill. Exact
    # fixed-window diagnosis must read the real payment owner completion.
    with db() as conn:
        conn.execute("UPDATE growth_conversion_outbox SET created_at=? WHERE conversion_type='payment_success' AND user_id=?",
                     ((start+timedelta(hours=2)).isoformat(), buyer))
        conn.commit()
    report = direct_entry_breakdown(now=now)
    assert report["complete"] and report["platforms"]["telegram"]["paid"] == 1
    assert report["maturity"]["items"][0]["mature_paid"] == 0
    assert report["maturity_168h"]["items"][0]["mature_paid"] == 1
    assert report["maturity"]["complete"] and report["maturity_168h"]["complete"]


def test_missing_or_future_timing_disables_mature_diagnosis(direct_settings):
    from services.funnel_analytics import direct_entry_breakdown

    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="bad-clock", creative="one")
    _direct_receipt(link, "telegram", 853103, now-timedelta(hours=48), demo_age=49)
    run_event_conversion_bridge_once()
    report = direct_entry_breakdown(now=now)
    assert report["complete"]  # source-backed historical projection exists
    assert not report["maturity"]["complete"] and not report["maturity_168h"]["complete"]
    assert report["maturity"]["mature_starts"] == 0


@pytest.mark.asyncio
async def test_private_owner_month_command_exposes_separate_long_window_all_channels(direct_settings, monkeypatch):
    from unittest.mock import AsyncMock
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    from services.messenger import admin_growth_budget
    from services.messenger.bridge import issue_bridge_token
    from services.roles import ROLE_ADMIN, grant_role

    def no_provider_calls(*args, **kwargs):
        raise AssertionError("owner read-only report must not contact a provider")

    monkeypatch.setattr("requests.post", no_provider_calls)
    monkeypatch.setattr("requests.get", no_provider_calls)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: now)
    link = create_ad_link("organic", campaign="month", creative="one")
    _direct_receipt(link, "telegram", 853104, now-timedelta(hours=192), demo_age=25)
    run_event_conversion_bridge_once()
    actor = 853105
    register_user_entry(actor, platform="telegram", external_user_id=str(actor))
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, GROWTH_AD_BUDGET_PERMISSION, True)
    mount = AsyncMock()
    monkeypatch.setattr(Message, "answer", mount)
    text = "/adfunding autopilot month"
    message = Message(message_id=7, date=now, chat=Chat(id=actor, type="private"),
                      from_user=User(id=actor, is_bot=False, first_name="fixture"), text=text)
    await ad_funding_cmd(message)
    tg_text = "\n".join(call.args[0] for call in mount.await_args_list)
    assert "первые 168 ч: зрелых 1" in tg_text and "первые 24 ч: зрелых 1" in tg_text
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
        assert "первые 168 ч: зрелых 1" in report and "первые 24 ч: зрелых 1" in report
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0] == 0


def test_registered_link_mismatch_blocks_mature_recommendation(direct_settings):
    from services.funnel_analytics import direct_entry_breakdown

    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="original", creative="one")
    _direct_receipt(link, "max", 853109, now-timedelta(hours=48), demo_age=10)
    run_event_conversion_bridge_once()
    with db() as conn:
        conn.execute("UPDATE admin_ad_links SET campaign='different' WHERE id=?", (link["id"],))
        conn.commit()
    report = direct_entry_breakdown(now=now)
    assert report["platforms"]["max"]["demo_ack"] == 1  # historical evidence retained
    assert not report["maturity"]["complete"]


@pytest.mark.parametrize(("listened", "paid", "expected"), [
    (15, 0, "direct_offer_review"), (15, 3, "direct_cost_review"),
])
def test_local_diagnostic_never_authorizes_spend_or_claims_winner(listened, paid, expected):
    from services.growth_autopilot_core import diagnose_growth_snapshot

    item = {"mature_starts": 20, "mature_demo_ack": listened, "mature_tariff_open": 10, "mature_paid": paid,
            "campaign": "one", "creative": "one", "platform": "vk", "registered_link_id": "1"}
    snapshot = {"direct_entry": {"maturity": {"horizon_hours": 24, "complete": True, "items": [item]}},
                "payments": {"evidence_available": True}, "funnel": {}, "access_alerts": {}}
    rec = next(rec for rec in diagnose_growth_snapshot(snapshot) if rec["kind"] == expected)
    assert "Бюджет не менять." in rec["recommended_action"]
    assert rec["autopilot_can_apply_now"] is False and rec["apply_mode"] == "manual_review_required"
    assert "Расход и CAC не подтверждены" in " ".join(rec["evidence"])
    snapshot["direct_entry"]["maturity"]["complete"] = False
    assert all(not rec["kind"].startswith("direct_") for rec in diagnose_growth_snapshot(snapshot))


def test_plausible_payment_projection_without_fulfillment_is_never_paid(direct_settings):
    from services.funnel_analytics import direct_entry_breakdown, format_direct_entry_breakdown

    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="conflict", creative="one")
    uid = _direct_receipt(link, "telegram", 853110, now-timedelta(hours=48), tariff_age=1)
    pending = direct_entry_breakdown(now=now)
    assert "Ожидают обработки: 1." in format_direct_entry_breakdown(pending)
    run_event_conversion_bridge_once()
    with db() as conn:
        conn.execute("UPDATE growth_conversion_outbox SET conversion_type='payment_success', "
                     "source_event='payment.succeeded', source_platform='yookassa', external_event_id='not-a-payment', "
                     "amount_minor=12300 WHERE user_id=? AND conversion_type='tariff_open'", (uid,))
        conn.commit()
    report = direct_entry_breakdown(now=now)
    assert not report["complete"] and report["evidence_conflicts"] == 1
    assert report["platforms"]["telegram"]["paid"] == 0
    assert not report["maturity"]["complete"]
    assert "Не подтверждены локальные доказательства: 1." in format_direct_entry_breakdown(report)


@pytest.mark.parametrize("raw", ["garbage", "2026-01-01T10:00:00", "2026-01-01T10:00:00+03:00", None])
def test_maturity_clock_never_accepts_noncanonical_utc(raw):
    from services.growth_conversion_event_bridge_core import canonical_evidence_time

    assert canonical_evidence_time(raw) is None


def test_mature_period_parser_preserves_existing_command_and_rejects_unknown_period():
    from services.admin_growth_funding_intent import funding_autopilot_period

    assert funding_autopilot_period("/adfunding autopilot") == "week"
    assert funding_autopilot_period("/adfunding autopilot week") == "week"
    assert funding_autopilot_period("/adfunding autopilot month") == "month"
    assert funding_autopilot_period("/adfunding autopilot all") is None


def test_yookassa_quote_cannot_follow_canonical_fulfillment(direct_settings, monkeypatch):
    from services.funnel_analytics import direct_entry_breakdown
    from services.payments import verified_reconciliation
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote

    now = datetime.now(timezone.utc).replace(microsecond=0)
    link = create_ad_link("organic", campaign="quote-clock", creative="one")
    buyer = _direct_receipt(link, "max", 853111, now-timedelta(hours=48))
    quote = CheckoutQuote("quote-clock", buyer, "practice_start_7", 12300, "RUB", "max", "")
    assert reserve_checkout_quote(quote)
    provider = {"id": "synthetic-quote-clock", "status": "succeeded", "paid": True,
                "amount": {"value": "123.00", "currency": "RUB"},
                "metadata": {"quote_version": "1", "intent_id": quote.intent_id, "kind": "tokens",
                             "user_id": str(buyer), "external_user_id": str(buyer),
                             "package_id": quote.package_id, "source": "max"}}
    assert bind_checkout_payment(quote, provider)
    with db() as conn:
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(), quote.intent_id))
        conn.commit()
    monkeypatch.setattr(verified_reconciliation, "verify_yookassa_webhook_with_provider", lambda _: provider)
    assert verified_reconciliation.record_verified_yookassa_webhook({"event": "payment.succeeded", "object": provider}).side_effects_done
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()["platforms"]["max"]["paid"] == 1
    with db() as conn:
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now+timedelta(days=1)).isoformat(), quote.intent_id))
        conn.commit()
    report = direct_entry_breakdown()
    assert not report["complete"] and report["platforms"]["max"]["paid"] == 0
