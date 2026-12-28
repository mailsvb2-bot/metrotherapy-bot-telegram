from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

from config.settings import settings
from handlers import share, start
from runtime import messenger_ingress, messenger_payloads
from services.accounts.identity import link_channel_to_account
from services.db import db
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.messenger.text_ui import handle_incoming_text
from services.referrals import get_referrer

RAW = 810650


@pytest.fixture
def referral_settings(monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "synthetic-token")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot")
    monkeypatch.setattr(settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED", "0")
    monkeypatch.setattr("requests.sessions.Session.request", lambda *a, **k: pytest.fail("external HTTP"))
    monkeypatch.setattr("aiohttp.ClientSession._request", lambda *a, **k: pytest.fail("external HTTP"))


def _account(platform, external):
    return register_user_entry(external, platform=platform, external_user_id=str(external)).user_id


def _linked_sender():
    # An unrelated active legacy account owns the low Telegram number.
    link_channel_to_account(RAW, "vk", str(RAW+200), verified=True)
    owner = _account("max", RAW+300)
    token = issue_bridge_token(owner, target_platform="telegram", created_from_platform="max",
                               created_from_external_user_id=str(RAW+300))
    assert register_user_entry(RAW, platform="telegram", external_user_id=str(RAW),
                               start_payload="bridge_"+token).user_id == owner
    bridge = issue_bridge_token(owner, target_platform="vk", created_from_platform="max",
                                created_from_external_user_id=str(RAW+300))
    assert register_user_entry(RAW+301, platform="vk", external_user_id=str(RAW+301),
                               start_payload="bridge_"+bridge).user_id == owner
    return owner


def _message(actor, text, *, chat_type="private", chat_id=None, bot=False):
    return Message(message_id=7, date=datetime.now(timezone.utc),
                   chat=Chat(id=actor if chat_id is None else chat_id, type=chat_type),
                   from_user=User(id=actor, is_bot=bot, first_name="Synthetic"), text=text)


def _callback(actor, data, *, chat_type="private", chat_id=None):
    msg = _message(999, "Menu", chat_type=chat_type, chat_id=actor if chat_id is None else chat_id, bot=True)
    return CallbackQuery(id="synthetic-callback", chat_instance="local",
                         from_user=User(id=actor, is_bot=False, first_name="Synthetic"),
                         message=msg, data=data)


def _share_payloads(markup):
    payloads = set()
    for row in markup.inline_keyboard:
        for button in row:
            if not button.url:
                continue
            query = parse_qs(urlparse(button.url).query)
            entry = query.get("url", [button.url])[0]
            args = parse_qs(urlparse(entry).query)
            token = args.get("start", args.get("ref", [""]))[0]
            payloads.add(token)
    return payloads


async def _redeem(channel, external, token, monkeypatch):
    if channel == "telegram":
        monkeypatch.setattr(start, "_open_main_menu_fail_open", AsyncMock())
        monkeypatch.setattr(Message, "answer", AsyncMock())
        await start.start_cmd(_message(external, "/start "+token))
        return _account("telegram", external)
    if channel == "vk":
        event={"object":{"message":{"from_id":external,"peer_id":external,"text":"Начать",
                                      "ref":token,"ref_source":"metrotherapy"}}}
        extracted=messenger_payloads.extract_vk_message(event)
        assert extracted["referral_ref"]==token
        normalized="start"
        event_type="message"
    else:
        event={"update_type":"bot_started","user":{"user_id":external},"chat_id":external+500,"payload":token}
        extracted=messenger_payloads.extract_max_message(event)
        normalized=messenger_ingress._entry_start_text(extracted["text"])
        event_type="bot_started"
    valid,account,_=messenger_ingress._process_and_persist(platform=channel,event_key="ref-"+uuid4().hex,
        payload=event,extracted=extracted,normalized_text=normalized,event_type=event_type)
    assert valid
    return account


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_real_linked_sender_share_and_three_recipient_routes(enabled, referral_settings, monkeypatch):
    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED", "1" if enabled else "0")
    owner=_linked_sender()
    token=f"ref_v2_{owner}" if enabled else f"ref_{owner}"
    answer=AsyncMock()
    monkeypatch.setattr(share,"safe_answer_callback",AsyncMock())
    monkeypatch.setattr(Message,"answer",answer)
    await share.share_menu(_callback(RAW,"share:menu"))
    assert _share_payloads(answer.await_args.kwargs["reply_markup"])=={token}
    for platform, external in (("vk",RAW+301),("max",RAW+300)):
        account,replies=handle_incoming_text(external,platform=platform,external_user_id=str(external),text="share")
        assert account==owner
        body="\n".join(reply.text for reply in replies)
        assert token in body and "https://vk.com/im?sel=-238191212" not in body
    for i,channel in enumerate(("telegram","vk","max")):
        account=await _redeem(channel,RAW+1000+i,token,monkeypatch)
        assert get_referrer(account)==owner
        assert await _redeem(channel,RAW+1000+i,token,monkeypatch)==account
        assert get_referrer(account)==owner
    from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
    run_event_conversion_bridge_once(batch_size=500)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (owner,)).fetchone()[0]==3
        assert conn.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id=?", (RAW,)).fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_measurement_tickets").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0 OR measurement_scope='first_party_link_v2'").fetchone()[0]==0


@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["telegram","vk","max"])
async def test_legacy_ambiguous_raw_never_credits_unrelated_account_and_reader_accepts_v2(channel,referral_settings,monkeypatch):
    owner=_linked_sender()
    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED","0")
    bad=await _redeem(channel,RAW+2000,f"ref_{RAW}",monkeypatch)
    assert get_referrer(bad) is None
    good=await _redeem(channel,RAW+2001,f"ref_v2_{owner}",monkeypatch)
    assert get_referrer(good)==owner
    unknown=await _redeem(channel,RAW+2002,"ref_999999999",monkeypatch)
    assert get_referrer(unknown) is None
    self_ext=RAW if channel=="telegram" else RAW+301 if channel=="vk" else RAW+300
    assert await _redeem(channel,self_ext,f"ref_v2_{owner}",monkeypatch)==owner
    assert get_referrer(owner) is None

@pytest.mark.asyncio
async def test_ambiguous_canonical_issuer_requires_reader_first_flag(referral_settings, monkeypatch):
    _linked_sender()
    # The unrelated low canonical account really belongs to this VK user.
    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED", "0")
    account, replies = handle_incoming_text(RAW+200,platform="vk",external_user_id=str(RAW+200),text="share")
    assert account == RAW
    text="\n".join(reply.text for reply in replies)
    assert "без бонуса за приглашение" in text and f"ref_{RAW}" not in text and "acq_none" in text
    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED", "1")
    account, replies = handle_incoming_text(RAW+200,platform="vk",external_user_id=str(RAW+200),text="share")
    assert f"ref_v2_{RAW}" in "\n".join(reply.text for reply in replies)
    recipient = await _redeem("max", RAW+3500, f"ref_v2_{RAW}", monkeypatch)
    assert get_referrer(recipient) == RAW
    other = _account("telegram", RAW+3501)
    await _redeem("max", RAW+3500, f"ref_v2_{other}", monkeypatch)
    assert get_referrer(recipient) == RAW  # first write wins, historical credit untouched


@pytest.mark.asyncio
async def test_private_picker_exact_request_and_send_edge_rebinding(referral_settings,monkeypatch):
    from aiogram import Bot
    from aiogram.types import SharedUser, UsersShared
    from services.pending import clear_pending
    from types import SimpleNamespace

    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED","0")
    owner=_linked_sender()
    answer=AsyncMock()
    monkeypatch.setattr(share,"safe_answer_callback",AsyncMock())
    monkeypatch.setattr(Message,"answer",answer)
    monkeypatch.setattr(share,"kb_main_async",AsyncMock(return_value=None))
    sent=AsyncMock(return_value=1)
    monkeypatch.setattr(share,"_deliver_share_messages",sent)
    queued=[]
    monkeypatch.setattr(share,"tm",lambda:SimpleNamespace(create=lambda coro,**kwargs: queued.append(coro)))
    await share.share_pick(_callback(RAW,"share:pick"))
    pending=share.peek_pending(owner)
    assert pending and share.peek_pending(RAW) is None
    data=pending.data
    assert data["payload"]==f"ref_{owner}" and data["link"].endswith(f"start=ref_{owner}")
    bot=Bot("123456:synthetic")
    def selected(request_id):
        return Message(message_id=8,date=datetime.now(timezone.utc),chat=Chat(id=RAW,type="private"),
            from_user=User(id=RAW,is_bot=False,first_name="Synthetic"),
            users_shared=UsersShared(request_id=request_id,users=[SharedUser(user_id=RAW+9999)])).as_(bot)
    try:
        # A stale/replayed picker result cannot consume the current request.
        await share.users_shared(selected(data["request_id"]+1))
        assert share.peek_pending(owner) is pending and not queued
        await share.users_shared(selected(data["request_id"]))
        assert share.peek_pending(owner) is None and len(queued)==1
        await queued.pop()
        assert sent.await_count==1 and sent.await_args.args[1]==owner
        assert sent.await_args.args[2]==[RAW+9999]
        assert f"ref_{owner}" in sent.await_args.args[3]

        await share.share_pick(_callback(RAW,"share:pick"))
        request_id=share.peek_pending(owner).data["request_id"]
        await share.users_shared(selected(request_id))
        assert len(queued)==1
        other=_account("max",RAW+4000)
        link_channel_to_account(other,"telegram",str(RAW),verified=True,replace_existing=True)
        await queued.pop()
        assert sent.await_count==1  # queued share cannot dispatch after a rebind
        assert "недоступна" in answer.await_args.args[0]
    finally:
        clear_pending(owner,"share")
        for task in queued:
            task.close()
        await bot.session.close()


@pytest.mark.asyncio
async def test_group_and_detached_identity_do_not_issue_or_accept_referral(referral_settings,monkeypatch):
    owner=_linked_sender()
    monkeypatch.setattr(share,"safe_answer_callback",AsyncMock())
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    await share.share_menu(_callback(RAW,"share:menu",chat_type="group",chat_id=-123))
    assert "недоступна" in answer.await_args.args[0] and "reply_markup" not in answer.await_args.kwargs
    monkeypatch.setattr(start,"_open_main_menu_fail_open",AsyncMock())
    target=RAW+3700
    await start.start_cmd(_message(target,f"/start ref_v2_{owner}",chat_type="group",chat_id=-123))
    assert get_referrer(target) is None
    vk={"object":{"message":{"from_id":target,"peer_id":2000000001,"text":f"/start ref_v2_{owner}"}}}
    assert messenger_payloads.extract_vk_message(vk) is None
    max_event={"message":{"sender":{"user_id":target},"recipient":{"chat_type":"chat"},
                          "body":{"text":f"/start ref_v2_{owner}"}}}
    assert messenger_payloads.extract_max_message(max_event) is None
    with db() as conn:
        conn.execute("DELETE FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?", (str(RAW),))
    await share.share_menu(_callback(RAW,"share:menu"))
    assert "недоступна" in answer.await_args.args[0]
