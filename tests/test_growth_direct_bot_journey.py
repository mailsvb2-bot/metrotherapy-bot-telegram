from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from handlers import start
from runtime import messenger_ingress, messenger_payloads
from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.events import log_runtime_event
from services.funnel_analytics import direct_entry_breakdown, measured_entry_breakdown
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.messenger.entrypoints import register_user_entry


def _account(platform, native_id):
    return int(register_user_entry(native_id, platform=platform, external_user_id=str(native_id)).user_id)


def _token(text):
    return re.search(r"/start (acq_d_[A-Za-z0-9_-]+)", text).group(1)


def _evidence(uid):
    with db() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT user_id,name,meta,source,correlation_id FROM events WHERE user_id=? "
            "AND name IN ('growth_direct_consent','funnel_start_command') ORDER BY id", (uid,)).fetchall()]


@pytest.fixture
def direct_settings(monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-for-direct-signature")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot")
    monkeypatch.setattr(settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "0")
    monkeypatch.delenv("GROWTH_CLICK_BASE_URL", raising=False)


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_direct_registered_entry_without_site_consent_and_no_fictitious_click(channel, direct_settings):
    uid = _account(channel, 843771)
    link = create_ad_link("yandex_direct", campaign="native_route", creative="one")
    assert {t["platform"] for t in link["direct_targets"]} == {"telegram", "vk", "max"}
    assert all("acq_" + link["payload"] in t["url"] for t in link["direct_targets"])
    prompt = growth.handle_direct_measurement_entry(uid, platform=channel, payload="acq_"+link["payload"])
    assert "Необязательно" in prompt
    token = _token(prompt)
    assert len(token) <= 64 and link["payload"] not in token
    before = _evidence(uid)
    assert len(before) == 1 and "native_route" not in before[0]["meta"]
    foreign = _account(channel, 843772)
    assert "Не удалось" in growth.handle_direct_measurement_entry(foreign, platform=channel, payload=token)
    other = "telegram" if channel != "telegram" else "max"
    assert "Не удалось" in growth.handle_direct_measurement_entry(uid, platform=other, payload=token)
    assert "включён" in growth.handle_direct_measurement_entry(uid, platform=channel, payload=token)
    assert "Не удалось" in growth.handle_direct_measurement_entry(uid, platform=channel, payload=token)
    rows = _evidence(uid)
    assert len(rows) == 3 and rows[1]["correlation_id"] == rows[2]["correlation_id"]
    assert rows[1]["name"] == "growth_direct_consent"
    assert json.loads(rows[2]["meta"])["entry_kind"] == "direct_bot"
    assert token not in str(rows)
    log_runtime_event(uid, event_type="sub_menu_open", source=channel, payload={})
    log_runtime_event(uid, event_type="audio_listened", source=channel,
                      payload={"sequence_key": "demo", "source": "manual_confirmed"})
    assert run_event_conversion_bridge_once().inserted == 3
    assert run_event_conversion_bridge_once().inserted == 0
    assert direct_entry_breakdown()["platforms"][channel] == {"starts": 1, "demo_ack": 1, "tariff_open": 1, "paid": 0}
    assert measured_entry_breakdown()[channel] == {"choices": 0, "starts": 0}
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE name IN ('ad_click_redirect','messenger_choice')").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0] == 0
    growth.withdraw_local_measurement(uid, platform=channel)
    assert direct_entry_breakdown()["platforms"][channel]["starts"] == 0


def test_vkontakte_native_ref_is_separate_from_message_and_rejects_group(direct_settings):
    event = {"object": {"message": {"from_id": 7381, "peer_id": 7381, "text": "Начать",
                                  "ref": "acq_ad_1", "ref_source": "metrotherapy"}}}
    extracted = messenger_payloads.extract_vk_message(event)
    assert extracted["measurement_ref"] == "acq_ad_1" and extracted["text"] == "start"
    event["object"]["message"]["peer_id"] = 2000001000
    assert "measurement_ref" not in messenger_payloads.extract_vk_message(event)


def test_native_ingress_direct_consent_calls_real_owner_for_vk_and_max(direct_settings):
    link = create_ad_link("vk_ads", campaign="route_ingress", creative="one")
    for n, platform in enumerate(("vk", "max"), 1):
        external = 873800+n
        text = "/start acq_" + link["payload"]
        extracted = {"user_id": external, "external_user_id": str(external), "username": None,
                     "display_name": None, "first_name": None, "text": text}
        ok, uid, count = messenger_ingress._process_and_persist(platform=platform, event_key=f"test-native-{n}",
            payload={"native": n}, extracted=extracted, normalized_text=text, event_type="message")
        assert ok and count >= 2
        # The same exact user-specific, expiring prompt delivered through the
        # common outbox is confirmed with a synthetic authenticated ingress.
        with db() as conn:
            raw = conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",
                               (platform, f"test-native-{n}")).fetchone()[0]
        token = _token(next(item["text"] for item in json.loads(raw) if "/start acq_d_" in item["text"]))
        command = "/start " + token
        valid, uid2, count2 = messenger_ingress._process_and_persist(platform=platform, event_key=f"test-native-confirm-{n}",
            payload={"native_confirm": n}, extracted={**extracted, "text": command},
            normalized_text=command, event_type="message")
        assert valid and uid2 == uid and count2 >= 2
        assert any(row["name"] == "growth_direct_consent" for row in _evidence(uid))


@pytest.mark.asyncio
async def test_telegram_direct_native_start_and_consent_use_existing_menu(direct_settings, monkeypatch):
    uid = _account("telegram", 895101)
    link = create_ad_link("organic", campaign="organic_native", creative="ref")
    monkeypatch.setattr(start, "_open_main_menu_fail_open", AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=895101, username=None,
        first_name=None, full_name=None), text="/start acq_"+link["payload"], answer=AsyncMock())
    monkeypatch.setattr(start, "_register_user_entry_safe", lambda *args: uid)
    await start.start_cmd(message)
    token = _token(message.answer.await_args.args[0])
    message.text = "/start "+token
    await start.start_cmd(message)
    assert "включён" in message.answer.await_args.args[0]
    assert len(_evidence(uid)) == 3



@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_functional_friend_referral_does_not_depend_on_analytics(channel, direct_settings):
    from services.referrals import get_referrer
    from services.messenger.links import build_messenger_targets

    referrer = _account("telegram", 984011)
    links = {item["platform"]: item["url"] for item in build_messenger_targets(referrer)}
    assert f"ref_{referrer}" in links[channel]
    uid = 984012
    if channel == "vk":
        event = {"object": {"message": {"from_id": uid, "peer_id": uid, "text": "Начать",
                                       "ref": f"ref_{referrer}", "ref_source": "metrotherapy"}}}
        extracted = messenger_payloads.extract_vk_message(event)
        assert extracted["referral_ref"] == f"ref_{referrer}"
        valid, account, _ = messenger_ingress._process_and_persist(platform="vk", event_key="referral-native",
            payload=event, extracted=extracted, normalized_text="start", event_type="message")
        assert valid
    else:
        account = register_user_entry(uid, platform=channel, external_user_id=str(uid),
                                      start_payload=f"ref_{referrer}").user_id
    assert get_referrer(account) == referrer
    assert direct_entry_breakdown()["platforms"][channel]["starts"] == 0


def test_direct_telegram_stars_purchase_is_fulfilled_and_attributed_without_site(direct_settings, monkeypatch):
    from services.payments import telegram_stars as stars
    from services.practice_tokens import get_wallet

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE", "explicit")
    buyer = _account("telegram", 895203)
    link = create_ad_link("direct_placement", campaign="native_paid", creative="one")
    prompt = growth.handle_direct_measurement_entry(buyer, platform="telegram", payload="acq_"+link["payload"])
    assert "включён" in growth.handle_direct_measurement_entry(buyer, platform="telegram", payload=_token(prompt))
    payload = stars.build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7", unique_invoice=True)
    order = stars.parse_stars_payload(payload)
    stars.reserve_invoice_measurement(order)
    payment = dict(user_id=buyer, payload=payload, total_amount=order.amount_xtr,
                   currency="XTR", telegram_charge_id="synthetic-native-direct-purchase")
    assert stars.record_successful_stars_payment(**payment).completed
    assert stars.record_successful_stars_payment(**payment).duplicate
    assert get_wallet(buyer).available_tokens == 7
    run_event_conversion_bridge_once()
    assert direct_entry_breakdown()["platforms"]["telegram"]["paid"] == 1
    assert measured_entry_breakdown()["telegram"]["choices"] == 0
    with db() as conn:
        row = conn.execute("SELECT attribution_json,dispatch_allowed FROM growth_conversion_outbox "
                           "WHERE conversion_type='payment_success' AND user_id=?", (buyer,)).fetchone()
        assert json.loads(row[0])["campaign"] == "native_paid" and row[1] == 0
