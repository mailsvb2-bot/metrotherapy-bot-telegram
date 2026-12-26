from __future__ import annotations

import base64
import hashlib
import hmac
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
    # The opaque hexadecimal field can coincidentally end in "ad", and the
    # expiry starts with "1". A substring match is not a disclosure of ad_1.
    # Check the authenticated token structure and independent keyed mask.
    assert len(token) <= 64
    match = re.fullmatch(r"acq_d_([0-9a-f]{16})_([0-9]{1,10})_([0-9a-f]{12})_([A-Z2-7]{16})", token)
    assert match is not None
    masked, expiry, nonce, tag = match.groups()
    namespace = f"metrotherapy/direct-consent/v1:{uid}:{channel}:"
    key = settings.BOT_TOKEN.encode()
    mask = int.from_bytes(hmac.new(key, (namespace + f"mask:{expiry}:{nonce}").encode(),
                                  hashlib.sha256).digest()[:8], "big")
    clear_id = int(link["payload"].removeprefix("ad_"))
    assert mask != 0 and int(masked, 16) != clear_id
    assert int(masked, 16) ^ mask == clear_id
    expected_tag = base64.b32encode(hmac.new(key, (namespace + f"{masked}_{expiry}_{nonce}").encode(),
                                            hashlib.sha256).digest()[:10]).decode()
    assert hmac.compare_digest(tag, expected_tag)
    before = _evidence(uid)
    assert len(before) == 1
    assert "native_route" not in before[0]["meta"]
    assert link["payload"] not in before[0]["meta"]
    assert token not in str(before)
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



def test_ciphertext_boundary_may_resemble_public_ad_id_without_disclosure(direct_settings, monkeypatch):
    """Reproduce the exact kind of accidental substring that failed hosted CI."""
    uid = _account("max", 843773)
    link = create_ad_link("yandex_direct", campaign="collision_fixture", creative="one")
    assert link["payload"] == "ad_1"
    now = 1798257116
    expiry = str(now + 1200)
    key = settings.BOT_TOKEN.encode()
    # Find a deterministic nonce whose encrypted ID ends in ad. For this
    # fixture the bounded sequence contains such a value, with no crypto mock.
    for index in range(65536):
        nonce = f"{index:012x}"
        signature = hmac.new(key, f"metrotherapy/direct-consent/v1:{uid}:max:mask:{expiry}:{nonce}".encode(),
                             hashlib.sha256).digest()
        masked = int.from_bytes(signature[:8], "big") ^ 1
        if masked & 255 == 0xad:
            break
    else:
        pytest.fail("fixture must exercise the ciphertext boundary collision")
    with monkeypatch.context() as scoped:
        scoped.setattr("secrets.token_hex", lambda size: nonce)
        prompt = growth.handle_direct_measurement_entry(uid, platform="max", payload="acq_ad_1", now_epoch=now)
    token = _token(prompt)
    assert "_ad_1" not in token  # Not an additional cleartext token field.
    assert "ad_1" in token  # Coincidental hex/expiry boundary, exactly as in CI.
    assert token.split("_")[2] == f"{masked:016x}"
    assert "ad_1" not in _evidence(uid)[0]["meta"]
    assert token not in str(_evidence(uid))
    # Tampering with the masked field still invalidates the signed capability.
    tampered = token.replace(f"{masked:016x}", f"{masked ^ 1:016x}", 1)
    assert "Не удалось" in growth.handle_direct_measurement_entry(uid, platform="max", payload=tampered,
                                                                  now_epoch=now)
    assert "включён" in growth.handle_direct_measurement_entry(uid, platform="max", payload=token, now_epoch=now)
    assert json.loads(_evidence(uid)[-1]["meta"])["payload"] == "ad_1"
    assert "Не удалось" in growth.handle_direct_measurement_entry(uid, platform="max", payload=token, now_epoch=now)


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


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
@pytest.mark.asyncio
async def test_admin_selects_native_destination_and_actual_entry_is_bound(channel, direct_settings, monkeypatch):
    from handlers.admin_reports import ad_links
    from handlers.admin_inline_reports import handle
    from services.admin_permissions import set_perm
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_ad_links import list_ad_links, resolve_ad_link_payload

    actor = 789900
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:adlinks", True)
    callback = SimpleNamespace(data="admin:adlinks:create:vk_ads", id="select-source")
    ctx = SimpleNamespace(uid=actor)
    edit = AsyncMock()
    monkeypatch.setattr(ad_links, "safe_edit", edit)
    assert await handle(callback, None, callback.data, ctx)
    buttons = [b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert f"admin:adlinks:create:vk_ads:{channel}" in buttons
    assert list_ad_links() == []
    callback.data = f"admin:adlinks:create:vk_ads:{channel}"
    callback.id = "confirm-destination"
    assert await handle(callback, None, callback.data, ctx)
    text = edit.await_args.args[1]
    link, = list_ad_links()
    assert resolve_ad_link_payload(link["start_payload"])["destination_messenger"] == channel
    target, = link["direct_targets"]
    assert target["platform"] == channel and target["url"] in text
    assert "Локальная атрибуция" in text and "Tracking-ссылка" not in text
    if channel != "telegram":
        assert "https://t.me/" not in text
    assert await handle(callback, None, callback.data, ctx)
    assert len(list_ad_links()) == 1
    uid = _account(channel, 843790)
    other = "telegram" if channel != "telegram" else "max"
    foreign = _account(other, 843791)
    payload = "acq_" + link["start_payload"]
    assert growth.handle_direct_measurement_entry(foreign, platform=other, payload=payload) == ""
    foreign_rows = _evidence(foreign)
    assert len(foreign_rows) == 1 and json.loads(foreign_rows[0]["meta"]) == {"platform": other, "measurement_declined": True}
    prompt = growth.handle_direct_measurement_entry(uid, platform=channel, payload=payload)
    assert "включён" in growth.handle_direct_measurement_entry(uid, platform=channel, payload=_token(prompt))
    assert direct_entry_breakdown()["platforms"][channel]["starts"] == 1
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE name='ad_click_redirect'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links WHERE request_digest<>''").fetchone()[0] == 1
    set_perm(actor, "admin:adlinks", False)
    callback.id = "revoked-owner"
    assert await handle(callback, None, callback.data, ctx)
    assert len(list_ad_links()) == 1
    assert "не подтверждена" in edit.await_args.args[1]


def test_destination_replay_conflict_and_missing_native_never_registers(direct_settings, monkeypatch):
    from services.admin_ad_links import create_selected_ad_link, list_ad_links, format_ad_links_report, ad_links_report
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_permissions import set_perm

    actor = 789901
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:adlinks", True)
    link = create_selected_ad_link("organic", "vk", actor_id=actor, callback_id="same")
    assert link["id"] == create_selected_ad_link("organic", "vk", actor_id=actor, callback_id="same")["id"]
    with pytest.raises(ValueError, match="Conflicting"):
        create_selected_ad_link("organic", "max", actor_id=actor, callback_id="same")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "")
    with pytest.raises(ValueError, match="не настроены"):
        create_selected_ad_link("organic", "max", actor_id=actor, callback_id="new")
    assert len(list_ad_links()) == 1
    assert "https://vk.me/" in format_ad_links_report(ad_links_report())
    assert "https://t.me/" not in format_ad_links_report(ad_links_report())


def test_site_choice_is_separate_and_replayed_callback_does_not_duplicate(direct_settings, monkeypatch):
    from services.admin_ad_links import create_selected_ad_link, list_ad_links, format_created_ad_link, resolve_ad_link_payload
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_permissions import set_perm
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    actor = 789902
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:adlinks", True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        links = list(pool.map(lambda _: create_selected_ad_link("yandex_direct", "site", actor_id=actor, callback_id="site-callback"), range(2)))
    assert links[0]["id"] == links[1]["id"] and len(list_ad_links()) == 1
    assert "destination_messenger" not in resolve_ad_link_payload(links[0]["payload"])
    assert "Tracking-ссылка для рекламы" in format_created_ad_link(links[0])
    assert growth.issue_measurement_ticket(links[0]["payload"], platform="vk")
    assert growth.issue_measurement_ticket(links[0]["payload"], platform="max")


@pytest.mark.asyncio
async def test_specific_direct_campaign_admin_selects_verified_native_with_no_site(direct_settings, monkeypatch):
    from services import growth_yandex_campaigns as direct
    from services.admin_ad_links import create_selected_direct_campaign_link, list_ad_links, resolve_ad_link_payload, manual_tracking_link
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_permissions import set_perm
    from handlers.admin_inline_reports import handle
    from handlers.admin_reports import ad_links

    for key in ("GROWTH_CLICK_BASE_URL", "METRO_GROWTH_CLICK_BASE_URL", "MESSENGER_PUBLIC_BASE_URL", "PAYMENT_PUBLIC_BASE_URL", "PUBLIC_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    actor = 789903
    grant_role(actor, ROLE_ADMIN)
    set_perm(actor, "admin:adlinks", True)
    set_perm(actor, "admin:growth:autopilot", True)
    cabinet = direct.YandexCampaigns("fixture-owner", "fixture-token", frozenset({17}), 100000)
    monkeypatch.setattr(direct.YandexCampaigns, "from_env", lambda: cabinet)
    calls = []
    foreign = False
    revoked = False

    def provider(url, *, json, **kwargs):
        assert json["method"] == "get" and kwargs["allow_redirects"] is False
        calls.append(url)
        if url.endswith("/clients"):
            return SimpleNamespace(status_code=200, json=lambda: {"result": {"Clients": [{"Login": "foreign" if foreign else "fixture-owner", "ClientId": 8}]}})
        assert json["params"]["SelectionCriteria"] == {"Ids": [17]}
        if revoked and "UnifiedCampaignFieldNames" in json["params"]:
            set_perm(actor, "admin:adlinks", False)
        return SimpleNamespace(status_code=200, json=lambda: {"result": {"Campaigns": [{"Id": 17, "Name": "Synthetic"}]}})

    monkeypatch.setattr(direct.requests, "post", provider)
    callback = SimpleNamespace(data="admin:adlinks:create:campaign", id="campaign-source")
    ctx = SimpleNamespace(uid=actor)
    edit = AsyncMock()
    monkeypatch.setattr(ad_links, "safe_edit", edit)
    assert await handle(callback, None, callback.data, ctx)
    assert "admin:adlinks:create:campaign:17" in [b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    callback.data = "admin:adlinks:create:campaign:17"
    assert await handle(callback, None, callback.data, ctx)
    buttons = [b.callback_data for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert "admin:adlinks:create:campaign:17:max" in buttons and not any(b.endswith(":site") for b in buttons)
    callback.data = "admin:adlinks:create:campaign:17:max"
    assert await handle(callback, None, callback.data, ctx)
    link, = list_ad_links()
    assert "https://max.ru/metrotherapy?start=acq_" in edit.await_args.args[1] and "fixture-owner" not in edit.await_args.args[1]
    resolved = resolve_ad_link_payload(link["start_payload"])
    assert resolved["campaign_id"] == "17" and resolved["destination_messenger"] == "max"
    assert manual_tracking_link(link["start_payload"]) is None
    assert create_selected_direct_campaign_link(17, "max", actor_id=actor)["payload"] == link["start_payload"]
    assert create_selected_direct_campaign_link(17, "vk", actor_id=actor)["payload"] != link["start_payload"]
    assert len(list_ad_links()) == 2
    with pytest.raises(direct.CampaignBlocked):
        create_selected_direct_campaign_link(99, "vk", actor_id=actor)
    foreign = True
    with pytest.raises(direct.CampaignBlocked):
        create_selected_direct_campaign_link(17, "telegram", actor_id=actor)
    foreign = False
    revoked = True
    with pytest.raises(PermissionError):
        create_selected_direct_campaign_link(17, "telegram", actor_id=actor)
    assert len(list_ad_links()) == 2
    assert all(url.endswith(("/clients", "/campaigns")) for url in calls)
