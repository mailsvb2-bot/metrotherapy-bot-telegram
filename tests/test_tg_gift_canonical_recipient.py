from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Chat, Message, User

from handlers import start
from services.accounts.identity import link_channel_to_account
from services.db import db
from services.gift_claims import create_gift_checkout_token, mark_gift_paid
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.practice_tokens import get_package

RAW = 810550
PACKAGE = "practice_antistress_60"


def _linked_recipient():
    # A legacy, unrelated account can have the same low number as a Telegram
    # external user. A verified bridge binds that Telegram user elsewhere.
    assert link_channel_to_account(RAW,"vk",str(RAW+200),verified=True)==RAW
    ext=RAW+300
    canonical=register_user_entry(ext,platform="max",external_user_id=str(ext)).user_id
    assert canonical != RAW
    bridge=issue_bridge_token(canonical,target_platform="telegram",created_from_platform="max",
                              created_from_external_user_id=str(ext))
    assert register_user_entry(RAW,platform="telegram",external_user_id=str(RAW),
                               start_payload="bridge_"+bridge).user_id==canonical
    return canonical


def _paid_gift():
    buyer=RAW+900
    charge="synthetic-gift-"+uuid4().hex
    token=create_gift_checkout_token(buyer_user_id=buyer,package_id=PACKAGE)
    mark_gift_paid(gift_token=token,buyer_user_id=buyer,package_id=PACKAGE,
                   provider="telegram_stars",provider_payment_id=charge,source_platform="telegram")
    return token


def _message(token, *, path, chat_type="private", chat_id=RAW, bot=False, actor=RAW):
    return Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=chat_id,type=chat_type),
                   from_user=User(id=actor,is_bot=bot,first_name="Synthetic"),
                   text=("/start "+token if path=="start" else token))


async def _route(message, path):
    if path=="start":
        await start.start_cmd(message)
    else:
        await start.claim_gift_text(message)


def _grant_rows(token):
    with db() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT user_id,package_id,tokens_granted FROM payment_token_grants WHERE provider='gift_claim' AND provider_payment_id=?",
            (token,)).fetchall()]


@pytest.mark.asyncio
@pytest.mark.parametrize("path",["start","text"])
async def test_real_private_tg_gift_credits_exact_linked_recipient_only(path,monkeypatch):
    canonical=_linked_recipient()
    token=_paid_gift()
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    keyboard=AsyncMock(return_value=None)
    monkeypatch.setattr(start,"kb_main_async",keyboard)
    menu=AsyncMock()
    monkeypatch.setattr(start,"_open_main_menu_fail_open",menu)
    msg=_message(token,path=path)
    await _route(msg,path)
    assert "Подарок активирован" in answer.await_args.args[0]
    assert keyboard.await_args.kwargs=={"user_id":canonical}
    assert menu.await_count==0  # legacy raw message menu must not read foreign account
    assert _grant_rows(token)==[{"user_id":canonical,"package_id":PACKAGE,"tokens_granted":get_package(PACKAGE).tokens}]
    # Actual replay through the other native route never adds a second grant.
    other="text" if path=="start" else "start"
    await _route(_message(token,path=other),other)
    assert "закреплён" in answer.await_args.args[0]
    assert len(_grant_rows(token))==1
    with db() as conn:
        gift=conn.execute("SELECT recipient_user_id,status FROM gift_claims WHERE gift_token=?",(token,)).fetchone()
        assert (int(gift["recipient_user_id"]),gift["status"])==(canonical,"claimed")
        entitlements=conn.execute("SELECT DISTINCT user_id FROM premium_entitlements WHERE provider='gift_claim' AND provider_payment_id=?",(token,)).fetchall()
        assert [int(r[0]) for r in entitlements]==[canonical]
        outbox=conn.execute("SELECT user_id,platform,external_user_id FROM premium_delivery_outbox WHERE idempotency_key LIKE ?",(f"premium_delivery:gift_claim:{token}:%",)).fetchall()
        assert outbox and all(int(row[0])==canonical for row in outbox)
        assert any(row[1]=="telegram" and row[2]==str(RAW) for row in outbox)
        assert not any(row[1]=="vk" and row[2]==str(RAW+200) for row in outbox)
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='gift_claim_attempt'",(RAW,)).fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='gift_claim_attempt'",(canonical,)).fetchone()[0]==2


@pytest.mark.asyncio
@pytest.mark.parametrize("case",["group","foreign_private","bot","registration_error","unverified_link","detached_binding","inactive_account"])
async def test_gift_invalid_private_binding_never_claims_or_opens_raw_menu(case,monkeypatch):
    canonical=_linked_recipient()
    token=_paid_gift()
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    keyboard=AsyncMock()
    menu=AsyncMock()
    monkeypatch.setattr(start,"kb_main_async",keyboard)
    monkeypatch.setattr(start,"_open_main_menu_fail_open",menu)
    if case=="registration_error":
        monkeypatch.setattr(start,"_register_user_entry_safe",lambda *a:None)
    elif case=="unverified_link":
        with db() as conn:
            conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform='telegram'",(canonical,))
    elif case=="detached_binding":
        from types import SimpleNamespace
        monkeypatch.setattr("services.accounts.identity.read_account_identity_binding",
                            lambda *a:SimpleNamespace(account_id=RAW,status="active",verified_at="synthetic"))
    elif case=="inactive_account":
        with db() as conn:
            conn.execute("UPDATE accounts SET status='merged' WHERE account_id=?",(canonical,))
    for path in ("start","text"):
        msg=_message(token,path=path,chat_type="group" if case=="group" else "private",
                     chat_id=RAW+1 if case in {"group","foreign_private"} else RAW,bot=case=="bot")
        await _route(msg,path)
        assert any(mark in answer.await_args.args[0] for mark in ("личного профиля","подтвердить Ваш профиль"))
    assert keyboard.await_count==menu.await_count==0 and _grant_rows(token)==[]
    with db() as conn:
        assert conn.execute("SELECT status FROM gift_claims WHERE gift_token=?",(token,)).fetchone()[0]=="paid"


@pytest.mark.asyncio
async def test_ordinary_first_seen_private_tg_gift_still_claims(monkeypatch):
    token=_paid_gift()
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    monkeypatch.setattr(start,"kb_main_async",AsyncMock(return_value=None))
    menu=AsyncMock()
    monkeypatch.setattr(start,"_open_main_menu_fail_open",menu)
    actor=RAW+700
    await _route(_message(token,path="start",chat_id=actor,actor=actor),"start")
    assert "Подарок активирован" in answer.await_args.args[0]
    assert _grant_rows(token)[0]["user_id"]==actor
    assert menu.await_count==1
