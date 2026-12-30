from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Chat, Message, User

from handlers import start
from runtime import messenger_ingress, messenger_payloads
from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.accounts.identity import link_channel_to_account, lock_verified_account_identity
from services.db import db
from services.funnel_analytics import direct_entry_breakdown
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from test_growth_direct_bot_journey import direct_settings, _token  # noqa:F401
from test_tg_gift_canonical_recipient import _paid_gift, _grant_rows


def _native(platform, actor, command, *, context="private", event_key="gift-native"):
    if platform == "vk":
        message = {"from_id": actor, "text": command}
        if context != "missing":
            message["peer_id"] = actor if context == "private" else 2000001000
        event = {"object": {"message": message}}
        extracted = messenger_payloads.extract_vk_message(event)
        event_type = "message_new"
    else:
        if context == "bot_started":
            event = {"update_type": "bot_started", "user": {"user_id": actor}, "chat_id": actor+800,
                     "payload": command.removeprefix("/start ")}
            event_type = "bot_started"
        else:
            message = {"sender": {"user_id": actor}, "body": {"text": command}}
            if context != "missing":
                message["recipient"] = {"chat_type": "dialog" if context == "private" else "chat"}
            event = {"update_type": "message_created", "message": message}
            event_type = "message_created"
        extracted = messenger_payloads.extract_max_message(event)
    if extracted is None:
        return None
    outcome = messenger_ingress._process_and_persist(
        platform=platform, event_key=event_key, payload=event, extracted=extracted,
        normalized_text=messenger_ingress._entry_start_text(extracted["text"]), event_type=event_type)
    if not outcome[0]:
        return outcome
    with db() as conn:
        raw = conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",
                           (platform, event_key)).fetchone()[0]
    return outcome, json.loads(raw)


def _assert_unclaimed(token):
    with db() as conn:
        status = conn.execute("SELECT status,recipient_user_id FROM gift_claims WHERE gift_token=?", (token,)).fetchone()
        assert tuple(status) == ("paid", None)
    assert _grant_rows(token) == []


@pytest.mark.parametrize("platform", ["vk", "max"])
@pytest.mark.parametrize("context", ["group", "missing"])
def test_nonprivate_native_gift_never_claims_or_mutates_commercial_entry(platform, context, direct_settings):
    token = _paid_gift()
    actor = 896001
    result = _native(platform, actor, "/start " + token, context=context)
    _assert_unclaimed(token)
    assert result is None or result == (False, 0, 0)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE name='funnel_start_command'").fetchone()[0] == 0


@pytest.mark.parametrize("platform", ["vk", "max"])
def test_native_private_gift_rejects_unverified_linked_recipient(platform, direct_settings):
    canonical = register_user_entry(896002, platform="telegram", external_user_id="896002").user_id
    actor = 896003
    bridge = issue_bridge_token(canonical, target_platform=platform, created_from_platform="telegram",
                                created_from_external_user_id="896002")
    assert register_user_entry(actor, platform=platform, external_user_id=str(actor), start_payload="bridge_"+bridge).user_id == canonical
    with db() as conn:
        conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform=?",
                     (canonical,platform))
    token = _paid_gift()
    _native(platform, actor, "/start "+token)
    _assert_unclaimed(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "vk", "max"])
async def test_private_gift_entry_does_not_inherit_earlier_advertising_campaign(platform, direct_settings, monkeypatch):
    actor = 896004
    account = register_user_entry(actor, platform=platform, external_user_id=str(actor)).user_id
    ad = create_ad_link("yandex_direct", campaign="prior_gift_campaign", creative="one")
    signed = growth.handle_direct_measurement_entry(account, platform=platform, payload="acq_"+ad["payload"])
    assert "включён" in growth.handle_direct_measurement_entry(account, platform=platform, payload=_token(signed))
    assert direct_entry_breakdown()["platforms"][platform]["starts"] == 1
    from services import sales_desk

    sales_desk.sync_sales_leads()
    lead = next(row for row in sales_desk.sales_desk_snapshot(sync=False)["leads"] if row["user_id"] == account)
    assert (lead["source"], lead["campaign"]) == ("yandex_direct", "prior_gift_campaign")
    token = _paid_gift()
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("external HTTP"))
    monkeypatch.setattr("aiohttp.ClientSession._request", lambda *a, **k: pytest.fail("external HTTP"))
    if platform == "telegram":
        answer = AsyncMock()
        monkeypatch.setattr(Message, "answer", answer)
        monkeypatch.setattr(start, "kb_main_async", AsyncMock(return_value=None))
        monkeypatch.setattr(start, "_open_main_menu_fail_open", AsyncMock())
        msg = Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type="private"),
                      from_user=User(id=actor,is_bot=False,first_name="Synthetic"),text="/start "+token)
        await start.start_cmd(msg)
        assert "Подарок активирован" in answer.await_args.args[0]
    else:
        result, replies = _native(platform, actor, "/start "+token)
        assert result[0] and result[1] == account
        assert "Подарок активирован" in replies[0]["text"]
    assert _grant_rows(token)[0]["user_id"] == account
    assert direct_entry_breakdown()["platforms"][platform]["starts"] == 0
    with db() as conn:
        reset = conn.execute("SELECT source,meta FROM events WHERE user_id=? AND name='funnel_start_command' ORDER BY id DESC",(account,)).fetchone()
        assert reset[0] == platform and json.loads(reset[1]) == {"platform":platform,"measurement_declined":True}
        assert token not in reset[1]
    lead_after = sales_desk.get_lead(lead["id"])
    assert (lead_after["source"], lead_after["campaign"]) == ("unknown","")

    # Actual next tariff surface: a received message/Telegram callback is
    # proven, but it does not carry the earlier campaign or an external dispatch.
    if platform == "telegram":
        from services.payments import subscription

        class MenuMessage:
            chat = SimpleNamespace(type="private", id=actor)
            message_id = 1

            async def edit_text(self, text, **kwargs):
                assert "пакет" in text.casefold()
                return self

        monkeypatch.setattr(subscription,"Message",MenuMessage)
        await subscription.sub_menu(SimpleNamespace(message=MenuMessage(),from_user=SimpleNamespace(id=actor,is_bot=False)))
    else:
        from services.messenger import delivery_outbox,reply_dispatcher

        sent = []

        class FakeSender:
            async def send_text(self,external_user_id,text,**kwargs):
                assert external_user_id == str(actor)
                sent.append(text)
                return 42 if platform == "vk" else {"body":{"mid":"synthetic-gift-tariff"}}

        monkeypatch.setattr(reply_dispatcher,"VkBotSender",FakeSender)
        monkeypatch.setattr(reply_dispatcher,"MaxBotSender",FakeSender)
        result,_ = _native(platform,actor,"pay",event_key="gift-followup-tariffs")
        assert result[0] and result[1] == account
        for _ in range(10):
            claimed = delivery_outbox.claim_due_deliveries(limit=20)
            if not claimed:
                break
            for item in claimed:
                await delivery_outbox._deliver_one(item)
        assert any("пакет" in text.casefold() for text in sent)
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once

    assert not run_event_conversion_bridge_once().error
    with db() as conn:
        row=conn.execute("SELECT measurement_scope,attribution_json,dispatch_allowed FROM growth_conversion_outbox "
                         "WHERE user_id=? AND conversion_type='tariff_open'",(account,)).fetchone()
        assert row and row[0] == "" and not json.loads(row[1]) and row[2] == 0


@pytest.mark.parametrize("platform,context", [("vk","private"), ("max","private"), ("max","bot_started")])
def test_verified_linked_native_gift_claims_exact_canonical_recipient_and_replays(platform,context,direct_settings):
    canonical = register_user_entry(896010,platform="telegram",external_user_id="896010").user_id
    actor = 896011
    bridge = issue_bridge_token(canonical,target_platform=platform,created_from_platform="telegram",
                                created_from_external_user_id="896010")
    assert register_user_entry(actor,platform=platform,external_user_id=str(actor),start_payload="bridge_"+bridge).user_id == canonical
    token = _paid_gift()
    outcome,replies = _native(platform,actor,"/start "+token,context=context)
    assert outcome[0] and outcome[1] == canonical and "Подарок активирован" in replies[0]["text"]
    outcome,replies = _native(platform,actor,token,event_key="gift-replay")
    assert outcome[0] and outcome[1] == canonical and "закреплён" in replies[0]["text"]
    assert len(_grant_rows(token)) == 1 and _grant_rows(token)[0]["user_id"] == canonical
    with db() as conn:
        gift = conn.execute("SELECT recipient_user_id,status FROM gift_claims WHERE gift_token=?",(token,)).fetchone()
        assert tuple(gift) == (canonical,"claimed")
        recipients = conn.execute("SELECT DISTINCT user_id FROM premium_entitlements "
                                  "WHERE provider='gift_claim' AND provider_payment_id=?",(token,)).fetchall()
        assert [row[0] for row in recipients] == [canonical]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram","vk","max"])
async def test_identity_change_at_claim_admission_never_pins_bearer_gift(platform,direct_settings,monkeypatch):
    actor = 896012
    account = register_user_entry(actor,platform=platform,external_user_id=str(actor)).user_id
    foreign = register_user_entry(896013,platform="telegram",external_user_id="896013").user_id
    token = _paid_gift()
    endpoint = start if platform == "telegram" else messenger_ingress
    original = endpoint.claim_gift_token

    def change_binding_then_claim(**kwargs):
        link_channel_to_account(foreign,platform,str(actor),verified=True,replace_existing=True)
        return original(**kwargs)

    monkeypatch.setattr(endpoint,"claim_gift_token",change_binding_then_claim)
    if platform == "telegram":
        answer = AsyncMock()
        monkeypatch.setattr(Message,"answer",answer)
        monkeypatch.setattr(start,"kb_main_async",AsyncMock(return_value=None))
        menu = AsyncMock()
        monkeypatch.setattr(start,"_open_main_menu_fail_open",menu)
        await start.start_cmd(Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type="private"),
                                     from_user=User(id=actor,is_bot=False,first_name="Synthetic"),text="/start "+token))
        assert "подтвердить Ваш профиль" in answer.await_args.args[0]
        assert menu.await_count == 0
    else:
        result,replies = _native(platform,actor,"/start "+token)
        assert result[0] and "подтвердить Ваш профиль" in replies[0]["text"]
    _assert_unclaimed(token)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id IN (?,?) AND name='funnel_start_command'",
                            (account,foreign)).fetchone()[0] == 0


@pytest.mark.parametrize("platform", ["telegram","vk","max"])
def test_default_verified_transaction_fence_remains_strict_for_ordinary_routes(platform,direct_settings):
    actor = 896014
    account = register_user_entry(actor,platform=platform,external_user_id=str(actor)).user_id
    with db() as conn:
        assert not lock_verified_account_identity(conn,account_id=account,platform=platform,external_user_id=str(actor))
        assert lock_verified_account_identity(conn,account_id=account,platform=platform,external_user_id=str(actor),
                                              allow_ordinary=True)
        assert not lock_verified_account_identity(conn,account_id=account,platform=platform,external_user_id=str(actor+1),
                                                  allow_ordinary=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["vk","max"])
async def test_rejected_native_gift_acknowledges_webhook_without_durable_bearer(platform,direct_settings,monkeypatch):
    from runtime import messenger_ingress_reliability as reliability
    from test_messenger_ingress_reliability import FakeRequest

    token = _paid_gift()
    actor = 896015
    if platform == "vk":
        payload = {"type":"message_new","event_id":"gift-group-test","object":{"message":{
            "from_id":actor,"peer_id":2000001000,"text":"/start "+token}}}
        monkeypatch.setattr(reliability.legacy,"_vk_secret_ok",lambda *_:True)
        handler = reliability.vk_webhook
    else:
        payload = {"update_type":"message_created","message":{"sender":{"user_id":actor},"recipient":{"chat_type":"chat"},
                    "body":{"text":"/start "+token}}}
        monkeypatch.setattr(reliability.legacy,"_max_secret_ok",lambda *_:True)
        handler = reliability.max_webhook
    response = await handler(FakeRequest(payload))
    assert response.status == 200
    _assert_unclaimed(token)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messenger_webhook_events").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["sqlite", "io", "schema"])
def test_native_gift_reset_and_pin_are_atomic_on_internal_event_storage_fault(failure,direct_settings,monkeypatch):
    import sqlite3
    from services import events
    from services.gift_claims import claim_gift_token

    actor = 896016
    account = register_user_entry(actor,platform="vk",external_user_id=str(actor)).user_id
    token = _paid_gift()
    actual = events.log_runtime_event
    def fail_after_write(*args,**kwargs):
        # Simulate the event receipt owner failing before the enclosing local
        # admission commits; the partial reset and gift pin must both roll back.
        actual(*args,**kwargs)
        if failure == "sqlite":
            raise sqlite3.OperationalError("synthetic event failure")
        if failure == "io":
            raise OSError("synthetic event failure")
        raise RuntimeError("event_receipt_schema_unavailable")

    with monkeypatch.context() as m:
        m.setattr(events,"log_runtime_event",fail_after_write)
        result=claim_gift_token(gift_token=token,recipient_user_id=account,
                                platform="vk",recipient_external_user_id=str(actor))
        assert not result.ok and result.status=="entry_retry"
    _assert_unclaimed(token)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'",(account,)).fetchone()[0]==0
    retry=claim_gift_token(gift_token=token,recipient_user_id=account,
                           platform="vk",recipient_external_user_id=str(actor))
    assert retry.ok and retry.status=="claimed"
    assert len(_grant_rows(token))==1


@pytest.mark.parametrize("failure", [TypeError, ValueError, RuntimeError])
def test_unexpected_gift_admission_programming_fault_is_not_hidden(failure,direct_settings,monkeypatch):
    from services import events
    from services.gift_claims import claim_gift_token

    actor = 896017
    account = register_user_entry(actor,platform="max",external_user_id=str(actor)).user_id
    token = _paid_gift()
    actual = events.log_runtime_event

    def unexpected_after_write(*args,**kwargs):
        actual(*args,**kwargs)
        raise failure("synthetic unexpected fault")

    monkeypatch.setattr(events,"log_runtime_event",unexpected_after_write)
    with pytest.raises(failure,match="synthetic unexpected fault"):
        claim_gift_token(gift_token=token,recipient_user_id=account,
                         platform="max",recipient_external_user_id=str(actor))
    _assert_unclaimed(token)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'",(account,)).fetchone()[0]==0


@pytest.mark.parametrize("failure", ["storage", "schema"])
def test_trusted_internal_gift_claim_preserves_admission_exception_contract(failure,direct_settings,monkeypatch):
    import sqlite3
    from services import gift_claims

    token = _paid_gift()
    error = sqlite3.OperationalError("synthetic failure") if failure == "storage" else RuntimeError("event_receipt_schema_unavailable")

    def fail(**_kwargs):
        raise error

    monkeypatch.setattr(gift_claims,"_acquire_gift_claim",fail)
    with pytest.raises(type(error)):
        gift_claims.claim_gift_token(gift_token=token,recipient_user_id=896018,platform="vk")
    _assert_unclaimed(token)


@pytest.mark.parametrize("platform", ["vk","max"])
def test_native_ingress_defense_rejects_gift_if_future_adapter_omits_private_boundary(platform,direct_settings,monkeypatch):
    token = _paid_gift()
    actor = 896019
    extracted = {"user_id":actor,"external_user_id":str(actor),"text":"/start "+token,
                 "private_entry":False,"username":None,"display_name":None,"first_name":None}
    monkeypatch.setattr(messenger_ingress,"try_claim_inbound_event",
                        lambda *_a,**_k:pytest.fail("unverified gift must never reach durable inbound claim"))
    outcome = messenger_ingress._process_and_persist(platform=platform,event_key="adapter-boundary",
        payload={"synthetic":True},extracted=extracted,normalized_text="/start "+token,event_type="message")
    assert outcome == (False,0,0)
    _assert_unclaimed(token)
