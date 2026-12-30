from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db
from services.growth_conversion_event_bridge_core import map_event_to_conversion
from services.migrations.growth_measurement_ticket_v1 import apply


def _rows(campaign):
    with db() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT id,user_id,name,meta,correlation_id,source FROM events WHERE meta LIKE ? ORDER BY id",
            (f"%{campaign}%",),
        ).fetchall()]


@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
def test_ticket_proves_only_one_consented_entry_and_replays_idempotently(channel):
    name = "ticket_" + channel
    link = create_ad_link("telegram_ads", campaign=name, creative="one")
    with db() as conn:
        apply(conn)
    token = growth.issue_measurement_ticket(link["payload"], platform=channel, now_epoch=1000)
    assert growth.is_measurement_ticket(token)
    with db() as conn:
        row = conn.execute("SELECT token_hash,platform,attribution_json FROM growth_measurement_tickets WHERE token_hash=?",
                           (growth._ticket_hash(token),)).fetchone()
        assert row is not None and row["platform"] == channel
        assert token not in row["attribution_json"]
    other = "max" if channel != "max" else "telegram"
    assert not growth.redeem_measurement_ticket(12345, platform=other, token=token, now_epoch=1001)
    account = 4611686018427387919 if channel != "telegram" else 12345
    assert growth.redeem_measurement_ticket(account, platform=channel, token=token, now_epoch=1001)
    assert growth.redeem_measurement_ticket(account, platform=channel, token=token, now_epoch=1002)
    assert not growth.redeem_measurement_ticket(12346, platform=channel, token=token, now_epoch=1002)
    events = _rows(name)
    assert [(row["user_id"], row["name"]) for row in events] == [
        (0,"ad_click_redirect"),(0,"messenger_choice"),(account,"funnel_start_command")]
    start = json.loads(events[-1]["meta"])
    assert start["measurement_scope"] == "first_party_link_v2" and start["platform"] == channel
    assert start["campaign"] == name and token not in events[-1]["meta"]
    conversion = map_event_to_conversion({"id": events[-1]["id"]+1, "user_id":account, "name":"sub_menu_open", "source":channel},
                                         attribution=start)
    assert conversion["attribution"]["measurement_scope"] == "first_party_link_v2"
    assert "payload" not in conversion["attribution"] and conversion["target_provider"] == "none"


def test_ticket_expiry_and_concurrent_redemption():
    link = create_ad_link("telegram_ads", campaign="ticket_race", creative="one")
    with db() as conn:
        apply(conn)
    # Use real epoch for the racing ticket; issue prunes previous expired rows.
    token = growth.issue_measurement_ticket(link["payload"], platform="vk")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda uid: growth.redeem_measurement_ticket(uid, platform="vk", token=token),
                                (123456, 123457)))
    assert results.count(True) == 1
    assert sum(row["name"] == "funnel_start_command" for row in _rows("ticket_race")) == 1
    expired = growth.issue_measurement_ticket(link["payload"], platform="max", now_epoch=1000)
    assert not growth.redeem_measurement_ticket(123456, platform="max", token=expired, now_epoch=2200)
    assert growth.prune_measurement_tickets(now_epoch=2200) >= 1


def test_ticket_issuance_rolls_back_analytics_failure_and_redemption_can_retry(monkeypatch):
    link = create_ad_link("telegram_ads", campaign="ticket_atomic", creative="one")
    with db() as conn:
        apply(conn)
    original = growth.log_runtime_event
    def fail_choice(*args, **kwargs):
        if kwargs["event_type"] == "messenger_choice":
            raise ValueError("synthetic analytics failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(growth, "log_runtime_event", fail_choice)
    with pytest.raises(ValueError, match="synthetic"):
        growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert not _rows("ticket_atomic")
    monkeypatch.setattr(growth, "log_runtime_event", original)
    token = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    def fail_start(*args, **kwargs):
        if kwargs["event_type"] == "funnel_start_command":
            raise ValueError("synthetic start failure")
        return original(*args, **kwargs)
    monkeypatch.setattr(growth, "log_runtime_event", fail_start)
    with pytest.raises(ValueError, match="synthetic"):
        growth.redeem_measurement_ticket(887766, platform="telegram", token=token)
    monkeypatch.setattr(growth, "log_runtime_event", original)
    assert growth.redeem_measurement_ticket(887766, platform="telegram", token=token)
    assert len(_rows("ticket_atomic")) == 3


def test_verified_yookassa_payment_uses_only_precheckout_consent_not_latest_or_provider_metadata():
    from datetime import datetime, timedelta, timezone
    from services.growth_conversion_hub import conversion_hub_snapshot, record_payment_conversion_dry_run_safe
    from growth_payment_fixture import fulfill_bound_quote
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote

    buyer = 98217731
    first = create_ad_link("telegram_ads", campaign="quote_first", creative="receipt")
    later = create_ad_link("telegram_ads", campaign="quote_later", creative="receipt")
    consent = growth.issue_measurement_ticket(first["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=consent)
    quote = CheckoutQuote("quote-consent-proof", buyer, "practice_start_7", 12300, "RUB", "telegram", "")
    assert reserve_checkout_quote(quote)
    payment = "consent-verified-payment"
    assert bind_checkout_payment(quote, {"id": payment, "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id,"user_id":str(buyer),"external_user_id":str(buyer),
                    "kind":"tokens","source":"telegram","package_id":"practice_start_7","quote_version":"1"}})
    # Force distinct seconds deterministically without sleeping. A newer
    # measured start after checkout must not capture this completed payment.
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        # Keep the exact choice causally before its shifted start; moving only
        # the start would manufacture a reversed, untrustworthy receipt.
        first_receipt = "growth-measurement:" + growth._ticket_hash(consent)
        assert conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='messenger_choice'",
                            ((now-timedelta(seconds=11)).isoformat(),first_receipt)).rowcount == 1
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'",
                     ((now-timedelta(seconds=10)).isoformat(),buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(),quote.intent_id))
    next_consent = growth.issue_measurement_ticket(later["payload"],platform="telegram")
    assert growth.redeem_measurement_ticket(buyer,platform="telegram",token=next_consent)
    result = fulfill_bound_quote(quote, payment, extra_metadata={"campaign": "provider-guess", "measurement_scope": "first_party_link_v2"})
    assert result.inserted
    with db() as conn:
        row=conn.execute("SELECT attribution_json,measurement_scope,dispatch_allowed FROM growth_conversion_outbox WHERE external_event_id=?",
                         (payment,)).fetchone()
        assert json.loads(row["attribution_json"])["campaign"]=="quote_first"
        assert row["measurement_scope"]=="first_party_link_v2" and row["dispatch_allowed"]==0
    assert conversion_hub_snapshot("all")["consent_counts"]["payment_success"] >= 1
    from services.growth_autopilot import build_growth_autopilot_snapshot
    cohorts = build_growth_autopilot_snapshot("all")["verified_acquisition"]["items"]
    assert next(c for c in cohorts if c["campaign"] == "quote_first")["paid"] == 1
    assert next(c for c in cohorts if c["campaign"] == "quote_later")["paid"] == 0
    # Withdrawal removes the ad link, not the canonical completed payment.
    # New consent cannot restore the preceding link.
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",
                     ((now-timedelta(days=2)).isoformat(), "%quote_first%"))
    assert growth.record_measured_start_safe(buyer, platform="telegram", payload="acq_none")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram",
        token=growth.issue_measurement_ticket(later["payload"], platform="telegram"))
    summary = build_growth_autopilot_snapshot("all")["verified_acquisition"]
    first_cohort = next(c for c in summary["items"] if c["campaign"] == "quote_first")
    assert (first_cohort["paid"], first_cohort["paid_yookassa"], first_cohort["paid_stars"],
            first_cohort["withdrawn"], first_cohort["mature_choices"], first_cohort["mature_paid"]) == (0,0,0,1,0,0)

    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE provider_charge_id=? AND processing_status='side_effects_done'", (payment,)).fetchone()[0] == 1

    # Legacy/unbound provider metadata can never assert verified consent.
    other=record_payment_conversion_dry_run_safe(source_platform="yookassa",source_event="payment.succeeded",
        external_event_id="legacy-unbound",user_id=buyer,amount_minor=12300,currency="RUB",
        attribution={"measurement_scope":"first_party_link_v2"})
    with db() as conn:
        assert conn.execute("SELECT measurement_scope FROM growth_conversion_outbox WHERE id=?",(other.row_id,)).fetchone()[0]==""


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["vk", "max"])
@pytest.mark.parametrize("direct_campaign", [False, True])
@pytest.mark.parametrize("explicit_withdrawal", [False, True])
async def test_real_landing_to_webhook_to_delivered_tariff_with_opt_out(monkeypatch, channel, direct_campaign, explicit_withdrawal):
    from urllib.parse import parse_qs, urlparse
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from runtime import messenger_webhooks
    from runtime.messenger_senders import MaxBotSender, VkBotSender
    from services.accounts.identity import link_channel_to_account
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.growth_conversion_hub import conversion_hub_snapshot
    from services.messenger import delivery_outbox, reply_dispatcher
    from services.messenger.links import settings

    account, external = (98217741, "98217742") if channel == "vk" else (98217743, "98217744")
    if direct_campaign:
        account, external = account + 100, str(int(external) + 100)
    baseline = conversion_hub_snapshot("all")["consent_counts"].get("tariff_open", 0)
    assert link_channel_to_account(account, channel, external, verified=True, link_source="hermetic_test") == account
    monkeypatch.setattr(settings, "VK_GROUP_ID", "123456")
    monkeypatch.setattr(settings, "VK_SECRET", "test-callback")
    monkeypatch.setattr(settings, "MAX_WEBHOOK_SECRET", "test-callback")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy")
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")

    sent = []
    async def vk_send(self, method, params):
        assert method == "messages.send"
        sent.append(params)
        return {"response": 99}

    def max_send(url, *, method, headers, payload, **kwargs):
        assert method == "POST"
        sent.append(payload)
        return {"message": {"body": {"mid": "test-message"}}}

    monkeypatch.setattr(VkBotSender, "_vk_method", vk_send)
    monkeypatch.setattr("runtime.messenger_max_sender.json_request", max_send)
    monkeypatch.setattr(reply_dispatcher, "VkBotSender", lambda: VkBotSender(token="test-token"))
    monkeypatch.setattr(reply_dispatcher, "MaxBotSender", lambda: MaxBotSender(token="test-token"))
    app = web.Application()
    messenger_webhooks._register_growth_routes(app)
    messenger_webhooks._register_vk_routes(app)
    messenger_webhooks._register_max_routes(app)
    from services.admin_ad_links import direct_campaign_link
    link = (direct_campaign_link("test-cabinet", 765 if channel == "vk" else 766, create=True) if direct_campaign
            else create_ad_link("telegram_ads", campaign="real_entry_" + channel, creative="one"))
    assert link
    campaign = link["campaign"]
    path = f"/pay/r/{link['payload']}/{channel}"

    async def inbound(client, command, *, seq, receipt="", group=False, button=False):
        seq += 1000 if direct_campaign else 0
        if channel == "vk":
            msg = {"from_id": int(external), "peer_id": 2000001000 if group else int(external), "id": seq, "text": command}
            if receipt:
                msg.update(ref=receipt, ref_source="metrotherapy")
            if button:
                msg["payload"] = {"command":"start"}
            envelope = {"group_id":123456, "secret":"test-callback", "type":"message_new",
                        "event_id":f"test-vk-{seq}", "object":{"message":msg}}
            response = await client.post("/webhooks/vk", json=envelope)
        else:
            envelope = {"update_type":"bot_started", "timestamp":seq, "user":{"user_id":int(external)},
                        "payload":receipt} if receipt and not group else {
                "update_type":"message_created", "timestamp":seq,
                "message":{"sender":{"user_id":int(external)},"recipient":{"chat_type":"chat" if group else "dialog"},
                           "body":{"mid":f"m{seq}","text":"/start "+receipt if receipt else command}}}
            if button:
                envelope["message"]["body"]["payload"] = {"command":"start"}
            response = await client.post("/webhooks/max", json=envelope,
                                         headers={"X-Max-Bot-Api-Secret":"test-callback"})
        assert response.status == 200, await response.text()
        for item in delivery_outbox.claim_due_deliveries(limit=20):
            await delivery_outbox._deliver_one(item)

    async with TestClient(TestServer(app)) as client:
        response = await client.post(path, headers={"Origin":"https://metrotherapy.ru"},
                                     data={"measurement":"allow"}, allow_redirects=False)
        assert response.status == 303
        field = "ref" if channel == "vk" else "start"
        receipt = parse_qs(urlparse(response.headers["Location"]).query)[field][0]
        assert growth.is_measurement_ticket(receipt)
        # A group/ambiguous envelope cannot consume a valid measurement
        # ticket or reset existing account consent. The same receipt still
        # works when the owner opens the actual private messenger entry.
        await inbound(client, "Начать", seq=11, receipt=receipt, group=True)
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'", (account,)).fetchone()[0] == 0
            assert conn.execute("SELECT 1 FROM growth_measurement_tickets WHERE token_hash=?", (growth._ticket_hash(receipt),)).fetchone()
        await inbound(client, "Начать", seq=1, receipt=receipt)
        await inbound(client, "Начать", seq=12, receipt="acq_none", group=True)
        await inbound(client, "/measurementoff", seq=13, group=True)
        # Native Back uses command=start on both keyboards. Both visible-only
        # and callback forms must retain the exact original acquisition.
        await inbound(client, "⬅️ Главное меню", seq=14)
        await inbound(client, "⬅️ Назад", seq=15, button=True)
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'", (account,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'", (account,)).fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM messenger_webhook_events WHERE status IN ('failed','dead_letter')").fetchone()[0] == 0
        await inbound(client, "pay", seq=2)
        assert sent
        from services.growth_autopilot import _verified_acquisition_snapshot
        pending = _verified_acquisition_snapshot("all", link=link)
        assert not pending["complete"] and pending["bridge_pending_choices"] == 1
        if explicit_withdrawal:
            await inbound(client, "/measurementoff", seq=3)
            assert "Локальный рекламный учёт отключён" in str(sent[-1])
            await inbound(client, "/measurementoff", seq=3)
            with db() as conn:
                assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'",
                                    (account,)).fetchone()[0] == 1
        else:
            declined = await client.get(path, allow_redirects=False)
            assert declined.status == 302
            marker = parse_qs(urlparse(declined.headers["Location"]).query)[field][0]
            assert marker == "acq_none"
            await inbound(client, "Начать", seq=3, receipt=marker)
        await inbound(client, "pay", seq=4)

    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        rows=[dict(row) for row in conn.execute(
            "SELECT attribution_json,measurement_scope,dispatch_allowed FROM growth_conversion_outbox "
            "WHERE user_id=? AND conversion_type='tariff_open' ORDER BY id", (account,)).fetchall()]
        assert [r["measurement_scope"] for r in rows] == ["first_party_link_v2",""]
        assert json.loads(rows[0]["attribution_json"])["campaign"] == campaign
        assert not json.loads(rows[1]["attribution_json"])
        assert all(r["dispatch_allowed"] == 0 and receipt not in r["attribution_json"] for r in rows)
    snapshot=conversion_hub_snapshot("all")
    assert snapshot["consent_counts"]["tariff_open"] == baseline + 1
    from services.growth_autopilot import build_growth_autopilot_snapshot
    cohort = next(c for c in build_growth_autopilot_snapshot("all")["verified_acquisition"]["items"]
                  if c["campaign"] == campaign)
    assert (cohort["choices"], cohort["starts"], cohort["tariff_open"]) == (1, 1, 0)
    assert cohort["withdrawn"] == 1
    if direct_campaign:
        from datetime import datetime, timedelta, timezone
        from services.growth_autopilot import _verified_acquisition_snapshot
        now = datetime.now(timezone.utc)
        different = direct_campaign_link("other-cabinet", 765 if channel == "vk" else 766, create=True)
        assert different and different["payload"] != link["payload"]
        assert growth.issue_measurement_ticket(different["payload"], platform=channel)
        scoped = _verified_acquisition_snapshot("all", start_utc=now-timedelta(hours=1),
                                               end_utc=now+timedelta(hours=1), link=link)
        assert scoped["complete"]
        assert (scoped["choices"], scoped["starts"], scoped["tariff_open"], scoped["paid"]) == (1, 1, 0, 0)
        assert different["campaign"] not in str(scoped)


@pytest.mark.asyncio
async def test_telegram_actual_start_handler_redeems_and_declined_marker_does_not_inherit(monkeypatch):
    from types import SimpleNamespace
    from handlers import start
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.payments import subscription

    account = 98217751
    link = create_ad_link("telegram_ads", campaign="telegram_actual_start", creative="one")
    receipt = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    opened, delivered = [], []

    async def menu(message):
        opened.append(message.text)

    class Message:
        chat = SimpleNamespace(type="private", id=account)
        message_id = 1

        async def edit_text(self, text, **kwargs):
            delivered.append((text, kwargs))
            return self

    monkeypatch.setattr(start, "send_main_menu", menu)
    monkeypatch.setattr(subscription, "Message", Message)
    user = SimpleNamespace(id=account, is_bot=False, username="test", full_name="Test", first_name="Test")
    from services.growth_autopilot import _verified_acquisition_snapshot
    for marker in (receipt, "acq_none"):
        before = len(_rows("telegram_actual_start"))
        await start.start_cmd(SimpleNamespace(text=f"/start {marker}", from_user=user, chat=SimpleNamespace(type="group", id=-100)))
        assert len(_rows("telegram_actual_start")) == before
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'", (account,)).fetchone()[0] == (0 if marker == receipt else 1)
        await start.start_cmd(SimpleNamespace(text=f"/start {marker}", from_user=user, chat=SimpleNamespace(type="private", id=account)))
        await subscription.sub_menu(SimpleNamespace(message=Message(), from_user=user))
        pending = _verified_acquisition_snapshot("all", link=link)
        if marker == receipt:
            assert not pending["complete"] and pending["bridge_pending_choices"] == 1
        else:
            assert pending["complete"] and pending["bridge_pending_choices"] == 0
    assert len(opened) == 4 and len(delivered) == 2
    assert all("Выберите пакет практик" in text for text, _ in delivered)
    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        rows=conn.execute("SELECT conversion_type,measurement_scope,dispatch_allowed FROM growth_conversion_outbox WHERE user_id=? ORDER BY id", (account,)).fetchall()
        assert [tuple(row) for row in rows] == [
            ("bot_start", "first_party_link_v2", 0), ("tariff_open", "first_party_link_v2", 0),
            ("tariff_open", "", 0),
        ]


def test_measurement_never_outlives_selected_channel_and_acquisition_window():
    from datetime import datetime, timedelta, timezone
    from services.events import log_runtime_event
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once

    account = 98217761
    link = create_ad_link("telegram_ads", campaign="old_measurement", creative="one")
    receipt = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(account, platform="telegram", token=receipt)
    log_runtime_event(account, event_type="sub_menu_open", source="vk")
    log_runtime_event(account, event_type="sub_menu_open", source="telegram")
    started_at = datetime.now(timezone.utc).replace(microsecond=0)-timedelta(days=31)
    with db() as conn:
        # Expire the original acquisition pair, not a forged receipt whose
        # start precedes its own consent choice.
        correlation_id = "growth-measurement:" + growth._ticket_hash(receipt)
        assert conn.execute("UPDATE events SET created_at=? WHERE correlation_id=? AND name='messenger_choice'",
                            ((started_at-timedelta(seconds=1)).isoformat(),correlation_id)).rowcount == 1
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'",
                     (started_at.isoformat(),account))
    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        rows=conn.execute("SELECT conversion_type,measurement_scope,attribution_json,dispatch_allowed FROM growth_conversion_outbox WHERE user_id=? ORDER BY id", (account,)).fetchall()
        assert len(rows) == 3 and tuple(rows[0])[0:2] == ("bot_start", "first_party_link_v2") and rows[0][3] == 0
        assert all(row[0]=="tariff_open" and row[1]=="" and json.loads(row[2])=={} and row[3]==0 for row in rows[1:])


def test_strict_receipt_never_silently_uses_legacy_schema(monkeypatch):
    from services import events

    monkeypatch.setattr(events, "_EVENTS_COLS_CACHE", {"user_id","name","meta","created_at"})
    with db() as conn:
        with pytest.raises(RuntimeError, match="event_receipt_schema_unavailable"):
            events.log_runtime_event(98217771,event_type="funnel_start_command",conn=conn,strict=True)


@pytest.mark.parametrize("failure", [OSError("test database outage"), ValueError("invalid test receipt")])
def test_unavailable_measurement_never_blocks_entry_or_logs_raw_ticket(monkeypatch, failure):
    def fail(*args, **kwargs):
        raise failure
    monkeypatch.setattr(growth, "redeem_measurement_ticket", fail)
    user = 98217781
    raw = "acq_" + "Z" * 32
    assert growth.record_measured_start_safe(user, platform="telegram", payload=raw)
    with db() as conn:
        row=conn.execute("SELECT meta,correlation_id FROM events WHERE user_id=? AND name='funnel_start_command'", (user,)).fetchone()
        assert row is not None and json.loads(row[0])=={"platform":"telegram"} and not row[1]


@pytest.mark.parametrize("failure_class", ["storage","invalid"])
def test_strict_event_storage_errors_propagate_and_legacy_events_fail_open(monkeypatch, failure_class):
    import sqlite3
    from services import events

    class BrokenConnection:
        def execute(self, *args, **kwargs):
            if failure_class=="storage":
                raise sqlite3.OperationalError("isolated storage failure")
            raise ValueError("isolated invalid event")

    monkeypatch.setattr(events,"_EVENTS_COLS_CACHE", {"user_id","name","meta","created_at","event_type","source","payload","timestamp_utc","decision_id","correlation_id"})
    error=sqlite3.OperationalError if failure_class=="storage" else ValueError
    with pytest.raises(error):
        events.log_runtime_event(98217782,event_type="funnel_start_command",conn=BrokenConnection(),strict=True)
    events.log_runtime_event(98217782,event_type="funnel_start_command",conn=BrokenConnection())


def test_verified_acquisition_cohort_is_a_single_receipt_not_an_aggregate_user_count():
    from datetime import datetime, timedelta, timezone
    from services.growth_autopilot import build_growth_autopilot_snapshot, build_growth_autopilot_report
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    from services.growth_conversion_hub import enqueue_conversion_dry_run
    from services.events import log_runtime_event

    campaign = "cohort_receipt_unique"
    link = create_ad_link("telegram_ads", campaign=campaign, creative="one")
    user = 98177821
    token = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(user, platform="telegram", token=token)
    assert growth.issue_measurement_ticket(link["payload"], platform="telegram")
    for _ in range(2):
        log_runtime_event(user, event_type="sub_menu_open", payload={}, source="telegram")
    bridge = run_event_conversion_bridge_once(batch_size=500)
    assert not bridge.error
    row = next(r for r in _rows(campaign) if r["name"] == "funnel_start_command")
    forged = enqueue_conversion_dry_run(conversion_type="payment_success", source_platform="yookassa",
        source_event="payment.succeeded", external_event_id="synthetic-wrong-account", user_id=user+1,
        amount_minor=1000, attribution={**json.loads(row["meta"]), "measurement_receipt":row["correlation_id"]})
    assert forged.inserted
    old = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE name='messenger_choice' AND meta LIKE ?",(old,f"%{campaign}%"))
        assert conn.execute("SELECT measurement_receipt FROM growth_conversion_outbox WHERE id=?", (forged.row_id,)).fetchone()[0] == ""
    summary = build_growth_autopilot_snapshot("all")["verified_acquisition"]
    assert summary["complete"]
    cohort = next(c for c in summary["items"] if c["campaign"] == campaign)
    assert (cohort["choices"], cohort["starts"], cohort["tariff_open"], cohort["paid"]) == (2,1,1,0)
    assert cohort["mature_choices"] == 2
    report = build_growth_autopilot_report("all")
    assert token not in report and row["correlation_id"] not in report
    assert "Подтверждённые переходы" in report

def test_direct_measurement_link_is_idempotent_and_manual_source_cannot_impersonate(monkeypatch):
    from services.admin_ad_links import direct_campaign_link, resolve_ad_link_payload
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    with ThreadPoolExecutor(max_workers=4) as executor:
        links = list(executor.map(lambda _: direct_campaign_link("same-cabinet", 876, create=True), range(8)))
    assert all(link == links[0] for link in links)
    link = links[0]
    assert link and link["source"] == "yandex_direct"
    assert resolve_ad_link_payload(link["payload"])["source"] == "yandex_direct"
    assert "same-cabinet" not in str(link)
    assert direct_campaign_link("other-cabinet", 876) is None
    other = direct_campaign_link("other-cabinet", 876, create=True)
    assert other and other["payload"] != link["payload"]
    manual = create_ad_link("yandex_direct", campaign=link["campaign"], creative=link["creative"])
    assert manual["payload"] != link["payload"]
    assert direct_campaign_link("same-cabinet", 876) == link
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://unrelated.example")
    assert direct_campaign_link("same-cabinet", 876) is None

def test_bound_cohort_query_does_not_count_or_scan_unrelated_receipts(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services.admin_ad_links import direct_campaign_link
    from services.growth_autopilot import _verified_acquisition_snapshot
    from services.events import log_runtime_event

    monkeypatch.setenv("GROWTH_CLICK_BASE_URL", "https://metrotherapy.ru")
    link = direct_campaign_link("limit-fixture", 123, create=True)
    foreign = direct_campaign_link("limit-fixture", 124, create=True)
    assert link and foreign
    assert growth.issue_measurement_ticket(link["payload"], platform="vk")
    with db() as conn:
        for i in range(2001):
            log_runtime_event(0, event_type="messenger_choice", source="growth_redirect",
                correlation_id=f"growth-measurement:{i+100000:064x}",
                payload={**foreign, "messenger":"vk", "measurement_scope":"first_party_link_v2"}, conn=conn, strict=True)
    now = datetime.now(timezone.utc)
    global_summary = _verified_acquisition_snapshot("all")
    assert not global_summary["complete"]
    selected = _verified_acquisition_snapshot("all", start_utc=now-timedelta(hours=1),
                                              end_utc=now+timedelta(hours=1), link=link)
    assert selected["complete"] and selected["choices"] == 1


@pytest.mark.parametrize("withdrawal", ["untracked", "command"])
def test_explicit_acquisition_decline_vetoes_pending_quote_even_after_new_consent(withdrawal):
    from datetime import datetime, timedelta, timezone

    from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote

    buyer = 98217792
    link = create_ad_link("telegram_ads", campaign="quote-withdrawn", creative="receipt")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    quote = CheckoutQuote("quote-declined-proof", buyer, "p10", 12300, "RUB", "telegram", "")
    assert reserve_checkout_quote(quote)
    payment = "consent-withdrawn-payment"
    assert bind_checkout_payment(quote, {"id": payment, "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id,"user_id":str(buyer),"external_user_id":str(buyer),
                    "kind":"tokens","source":"telegram","package_id":"p10","quote_version":"1"}})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'",
                     ((now-timedelta(seconds=10)).isoformat(),buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(),quote.intent_id))
    if withdrawal == "command":
        growth.withdraw_local_measurement(buyer, platform="vk")
    else:
        assert growth.record_measured_start_safe(buyer, platform="telegram", payload="acq_none")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    result = record_payment_conversion_dry_run_safe(source_platform="yookassa", source_event="payment.succeeded",
        external_event_id=payment,user_id=buyer,amount_minor=12300,currency="RUB")
    assert result.inserted and not result.error
    with db() as conn:
        row = conn.execute("SELECT measurement_scope,attribution_json FROM growth_conversion_outbox WHERE id=?", (result.row_id,)).fetchone()
        assert tuple(row) == ("", "{}")


@pytest.mark.parametrize("provider", ["yookassa", "telegram", "vk", "max", "telegram_stars"])
def test_same_account_consent_cannot_be_promoted_to_paid_cohort_by_generic_enqueue(provider):
    from services.growth_conversion_hub import enqueue_conversion_dry_run
    from services.growth_conversion_event_bridge_core import trusted_start_attribution
    from services.growth_autopilot import build_growth_autopilot_snapshot

    campaign = "unfulfilled_" + provider
    uid = 93550201
    link = create_ad_link("yandex_direct", campaign=campaign, creative="one")
    assert growth.redeem_measurement_ticket(uid, platform="telegram",
        token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    event = next(r for r in _rows(campaign) if r["name"] == "funnel_start_command")
    proof = trusted_start_attribution(event["meta"], source=event["source"], correlation_id=event["correlation_id"])
    item = enqueue_conversion_dry_run(conversion_type="payment_success", source_platform=provider,
        source_event="payment.succeeded", external_event_id="synthetic-unfulfilled-" + provider,
        user_id=uid, amount_minor=1000, currency="XTR" if provider == "telegram_stars" else "RUB",
        attribution=proof)
    assert item.inserted
    with db() as conn:
        row = conn.execute("SELECT measurement_scope,measurement_receipt,dispatch_allowed FROM growth_conversion_outbox WHERE id=?",
                           (item.row_id,)).fetchone()
        assert tuple(row) == ("", "", 0)
    cohort = next(x for x in build_growth_autopilot_snapshot("all")["verified_acquisition"]["items"] if x["campaign"] == campaign)
    assert cohort["starts"] == 1 and cohort["paid"] == 0


@pytest.mark.parametrize("amount,currency,gift", [(9999,"RUB",False), (12300,"USD",False), (12300,"RUB",True)])
def test_bound_invoice_mismatched_fulfillment_terms_do_not_enter_paid_campaign(amount, currency, gift):
    from datetime import datetime, timedelta, timezone
    from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
    from services.payments.yookassa_quotes import CheckoutQuote, reserve_checkout_quote, bind_checkout_payment

    buyer = 98217731
    link = create_ad_link("yandex_direct", campaign="quote_terms", creative="receipt")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram",
                                      token=growth.issue_measurement_ticket(link["payload"], platform="telegram"))
    quote = CheckoutQuote("quote-terms-proof", buyer, "p10", 12300, "RUB", "telegram", "")
    assert reserve_checkout_quote(quote)
    payment = "consent-verified-terms"
    assert bind_checkout_payment(quote, {"id": payment, "amount":{"value":"123.00","currency":"RUB"},
        "metadata":{"intent_id":quote.intent_id,"user_id":str(buyer),"external_user_id":str(buyer),
                    "kind":"tokens","source":"telegram","package_id":"p10","quote_version":"1"}})
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with db() as conn:
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? AND name='funnel_start_command'",
                     ((now-timedelta(seconds=10)).isoformat(),buyer))
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((now-timedelta(seconds=5)).isoformat(),quote.intent_id))
    result = record_payment_conversion_dry_run_safe(source_platform="yookassa", source_event="payment.succeeded",
        external_event_id=payment,user_id=buyer,amount_minor=amount,currency=currency,gift=gift)
    assert result.inserted and not result.error
    with db() as conn:
        row=conn.execute("SELECT measurement_scope,measurement_receipt,dispatch_allowed FROM growth_conversion_outbox WHERE id=?",
                         (result.row_id,)).fetchone()
        assert tuple(row) == ("","",0)


def test_cohort_corrupt_or_duplicate_receipt_cannot_generate_campaign_recommendations():
    from datetime import datetime, timedelta, timezone
    from services.growth_creative_diagnostics import build_verified_acquisition_cohorts, format_verified_acquisition_cohorts

    now = datetime.now(timezone.utc)
    base = {"correlation_id": "growth-measurement:"+"b"*64,
            "created_at": (now-timedelta(days=2)).replace(tzinfo=None).isoformat(),
            "meta":{"source":"yandex_direct","campaign":"conflict","creative":"one",
                    "messenger":"telegram","measurement_scope":"first_party_link_v2"}}
    corrupt = [dict(base, starts=2, paid_yookassa=True),
               dict(base, starts=1, paid_stars=True),
               dict(base, correlation_id="bad"),
               dict(base, correlation_id="growth-measurement:"+"c"*64, meta={**base["meta"], "messenger":"unknown"}),
               dict(base, correlation_id="growth-measurement:"+"d"*64, created_at="bad"),
               dict(base, correlation_id="growth-measurement:"+"e"*64, created_at=(now+timedelta(days=1)).isoformat()),
               dict(base, correlation_id="growth-measurement:"+"f"*64, starts=0, paid_stars=True)]
    summary = build_verified_acquisition_cohorts(corrupt, complete=True, now=now)
    assert not summary["complete"] and summary["paid"] == 0
    report = "\n".join(format_verified_acquisition_cohorts(summary))
    assert "Не использовать для оптимизации" in report and base["correlation_id"] not in report
    empty = build_verified_acquisition_cohorts([], complete=True, now=now)
    assert "Отсутствие данных не означает нулевую эффективность" in "\n".join(format_verified_acquisition_cohorts(empty))


def test_outstanding_ticket_cannot_restore_account_consent_after_withdrawal():
    from services.messenger.entrypoints import register_user_entry
    from services.accounts.identity import link_channel_to_account
    from services.events import log_runtime_event
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once

    buyer = 98217798
    register_user_entry(buyer, platform="telegram", external_user_id=str(buyer))
    link_channel_to_account(buyer, "vk", "9981", verified=True)
    link = create_ad_link("telegram_ads", campaign="withdrawal-ticket-order", creative="one")
    first = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=first)
    outstanding = growth.issue_measurement_ticket(link["payload"], platform="vk")
    growth.withdraw_local_measurement(buyer, platform="vk")
    assert not growth.redeem_measurement_ticket(buyer, platform="vk", token=outstanding)
    # A replay of already-used consent does not create a new consent event.
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=first)
    log_runtime_event(buyer, event_type="sub_menu_open", source="telegram")
    fresh = growth.issue_measurement_ticket(link["payload"], platform="telegram")
    assert growth.redeem_measurement_ticket(buyer, platform="telegram", token=fresh)
    log_runtime_event(buyer, event_type="sub_menu_open", source="telegram")
    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        rows = conn.execute("SELECT conversion_type,measurement_scope,dispatch_allowed FROM growth_conversion_outbox WHERE user_id=? ORDER BY id", (buyer,)).fetchall()
        assert [tuple(row) for row in rows] == [
            ("bot_start", "first_party_link_v2", 0), ("tariff_open", "", 0),
            ("bot_start", "first_party_link_v2", 0), ("tariff_open", "first_party_link_v2", 0),
        ]
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'", (buyer,)).fetchone()[0] == 2
        event = conn.execute("SELECT name,meta FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'", (buyer,)).fetchone()
        assert json.loads(event[1]) == {"measurement_declined": True}


def test_strict_withdrawal_receipt_failure_is_visible_and_rolls_back(monkeypatch):
    from services.messenger import text_ui_router
    from services.messenger.entrypoints import register_user_entry

    account = 9807001
    register_user_entry(account, platform="telegram", external_user_id=str(account))
    with pytest.raises(growth.MeasurementWithdrawalError, match="invalid_measurement_actor"):
        growth.withdraw_local_measurement(0, platform="telegram")
    with pytest.raises(growth.MeasurementWithdrawalError, match="invalid_measurement_actor"):
        growth.withdraw_local_measurement(account, platform="unknown")

    original = growth.log_runtime_event

    def incomplete_write(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("event_receipt_schema_unavailable")

    monkeypatch.setattr(growth, "log_runtime_event", incomplete_write)
    with pytest.raises(growth.MeasurementWithdrawalError, match="measurement_receipt_unavailable"):
        growth.withdraw_local_measurement(account, platform="telegram")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'",
                            (account,)).fetchone()[0] == 0
    # Native UI cannot state success on the same failed strict write.
    for platform, external in (("vk", "16123"), ("max", "16124")):
        actor, replies = text_ui_router.handle_incoming_text(
            int(external), platform=platform, external_user_id=external, text="/measurementoff")
        assert actor > 0
        assert replies[0].text == growth.MEASUREMENT_WITHDRAWAL_FAILED
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'",
                                (actor,)).fetchone()[0] == 0
