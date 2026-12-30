from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.types import CallbackQuery, Chat, Message, User

from handlers import gift_flow
from services.db import db
from services.messenger.entrypoints import register_user_entry


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['paid', 'missing', 'unpaid', 'expired', 'hard', 'claimed', 'group'])
async def test_real_legacy_duration_gift(case, monkeypatch):
    actor = 896771
    register_user_entry(actor, platform='telegram', external_user_id=str(actor))
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE', 'hard' if case == 'hard' else 'off')
    with db() as conn:
        if case != 'missing':
            conn.execute('INSERT INTO gift_codes(code,scope,days,created_by,created_at,paid,status,claimed_by,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                         ('legacysecret', 'both', 5, actor, datetime.now(timezone.utc).isoformat(), int(case != 'unpaid'), 'claimed' if case == 'claimed' else 'created', actor if case == 'claimed' else None, '2020-01-01T00:00:00+00:00' if case == 'expired' else None))
    answer = AsyncMock()
    monkeypatch.setattr(Message, 'answer', answer)
    monkeypatch.setattr(Message, 'edit_text', AsyncMock())
    monkeypatch.setattr(gift_flow, 'safe_answer_callback', AsyncMock())
    user = User(id=actor, is_bot=False, first_name='Synthetic')
    msg = Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(id=actor if case != 'group' else -10000,type='private' if case != 'group' else 'group'),from_user=user)
    for key in ('accept','accept','time'):
        await (gift_flow.gift_accept if key == 'accept' else gift_flow.gift_time)(CallbackQuery(id=key,from_user=user,chat_instance='test',message=msg,data=f'gift:{key}:legacysecret'))
    with db() as conn:
        grant = conn.execute('SELECT total_morning,total_evening FROM subscriptions WHERE user_id=?',(actor,)).fetchone()
        record = conn.execute('SELECT status,redeemed_by FROM gift_codes WHERE code=?',('legacysecret',)).fetchone()
    if case == 'paid':
        assert tuple(grant) == (5,5)
        assert tuple(record) == ('activated',actor)
    else:
        assert grant is None
        assert not any('Подарок активирован' in a.args[0] for a in answer.await_args_list)
        if record:
            assert tuple(record) == ('claimed' if case == 'claimed' else 'created', None)


def test_legacy_gift_canonical_binding_and_atomic_retry(monkeypatch):
    import sqlite3
    from services.gifts import legacy_gift_for_private_actor
    from services import subscription

    actor, owner = 896772, 896773
    register_user_entry(actor, platform='telegram', external_user_id=str(actor))
    owner = register_user_entry(owner, platform='vk', external_user_id=str(owner)).user_id
    with db() as conn:
        conn.execute('UPDATE account_channel_identities SET account_id=?,verified_at=? WHERE platform=? AND external_user_id=?', (owner,datetime.now(timezone.utc).isoformat(),'telegram',str(actor)))
        conn.execute('INSERT INTO gift_codes(code,scope,days,created_by,created_at,paid,status) VALUES(?,?,?,?,?,?,?)', ('legacysecret','morning',5,owner,datetime.now(timezone.utc).isoformat(),1,'created'))
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','off')
    actual = subscription.grant_tx
    def fail_after_grant(*args, **kwargs):
        actual(*args, **kwargs)
        raise sqlite3.OperationalError('synthetic rollback')
    monkeypatch.setattr(subscription,'grant_tx',fail_after_grant)
    assert not legacy_gift_for_private_actor('legacysecret',actor,activate=True).ok
    with db() as conn:
        assert conn.execute('SELECT status FROM gift_codes WHERE code=?',('legacysecret',)).fetchone()[0] == 'created'
        assert conn.execute('SELECT COUNT(*) FROM subscriptions WHERE user_id IN (?,?)',(actor,owner)).fetchone()[0] == 0
    monkeypatch.setattr(subscription,'grant_tx',actual)
    assert legacy_gift_for_private_actor('legacysecret',actor,activate=False).account_id == owner
    assert legacy_gift_for_private_actor('legacysecret',actor,activate=True).ok
    assert legacy_gift_for_private_actor('legacysecret',actor,activate=True).ok
    with db() as conn:
        assert tuple(conn.execute('SELECT user_id,total_morning,total_evening FROM subscriptions WHERE user_id IN (?,?)',(actor,owner)).fetchone()) == (owner,5,0)
        assert conn.execute('SELECT COUNT(*) FROM events WHERE meta LIKE ?',('%legacysecret%',)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='gift_accepted'",(owner,)).fetchone()[0] == 1


def test_legacy_gift_concurrent_replays_preserve_one_duration_grant(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from services.gifts import legacy_gift_for_private_actor

    actor = 896780
    register_user_entry(actor, platform='telegram', external_user_id=str(actor))
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','off')
    with db() as conn:
        conn.execute('INSERT INTO gift_codes(code,scope,days,created_by,created_at,paid,status) VALUES(?,?,?,?,?,?,?)', ('legacysecret','both',5,actor,datetime.now(timezone.utc).isoformat(),1,'created'))
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: legacy_gift_for_private_actor('legacysecret',actor,activate=True), range(8)))
    assert all(result.ok for result in results)
    with db() as conn:
        assert tuple(conn.execute('SELECT total_morning,total_evening FROM subscriptions WHERE user_id=?',(actor,)).fetchone()) == (5,5)
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='gift_accepted'",(actor,)).fetchone()[0] == 1


def _legacy_voucher(actor, *, scope='both', days=5, expires=None, target=None):
    with db() as conn:
        conn.execute('INSERT INTO gift_codes(code,scope,days,created_by,created_at,paid,status,recipient_id,expires_at) VALUES(?,?,?,?,?,?,?,?,?)',
                     ('legacysecret',scope,days,actor,datetime.now(timezone.utc).isoformat(),1,'created',target,expires))


def _assert_legacy_intact():
    with db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM subscriptions').fetchone()[0] == 0
        assert tuple(conn.execute('SELECT status,claimed_by,redeemed_by FROM gift_codes WHERE code=?',('legacysecret',)).fetchone()) == ('created',None,None)


@pytest.mark.parametrize('case', ['unbound','invalid-actor','oversized-code','blank-code','revoked-between-read-and-lock','unverified-linked','targeted-linked','foreign-target','malformed-expiry','malformed-days','unknown-scope','zero-days'])
def test_legacy_owner_preserves_voucher_on_unproven_authority_or_terms(case, monkeypatch):
    from services.accounts import identity
    from services.gifts import legacy_gift_for_private_actor

    actor = 896881
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','off')
    if case != 'unbound':
        register_user_entry(actor,platform='telegram',external_user_id=str(actor))
    target = actor+1 if case == 'foreign-target' else actor if case == 'targeted-linked' else None
    if case in ('unverified-linked','targeted-linked'):
        owner = register_user_entry(actor+2,platform='vk',external_user_id=str(actor+2)).user_id
        with db() as conn:
            conn.execute('UPDATE account_channel_identities SET account_id=?,verified_at=? WHERE platform=? AND external_user_id=?',
                         (owner,None if case=='unverified-linked' else datetime.now(timezone.utc).isoformat(),'telegram',str(actor)))
    if case == 'revoked-between-read-and-lock':
        actual = identity.read_account_identity_binding
        def revoke_after_read(*args, **kwargs):
            snapshot = actual(*args, **kwargs)
            with db() as conn:
                conn.execute("UPDATE accounts SET status='inactive' WHERE account_id=?",(actor,))
            return snapshot
        monkeypatch.setattr(identity,'read_account_identity_binding',revoke_after_read)
    _legacy_voucher(actor,scope='unknown' if case=='unknown-scope' else 'both',
                    days='invalid' if case=='malformed-days' else 0 if case=='zero-days' else 5,
                    expires='invalid' if case=='malformed-expiry' else None,target=target)
    code = 'x'*53 if case=='oversized-code' else '' if case=='blank-code' else 'legacysecret'
    result = legacy_gift_for_private_actor(code,0 if case=='invalid-actor' else actor,activate=True)
    assert not result.ok
    _assert_legacy_intact()


def test_legacy_targeted_future_voucher_and_failed_receipt_rollback(monkeypatch):
    from services import events
    from services.gifts import legacy_gift_for_private_actor

    actor = 896882
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','off')
    register_user_entry(actor,platform='telegram',external_user_id=str(actor))
    _legacy_voucher(actor, expires='2099-01-01T00:00:00+00:00', target=actor)
    assert legacy_gift_for_private_actor('legacysecret',actor,activate=False).ok
    actual = events.log_runtime_event
    for failure in ('event_receipt_schema_unavailable','unexpected programming failure'):
        def fail_receipt(*args, **kwargs):
            actual(*args, **kwargs)
            raise RuntimeError(failure)
        monkeypatch.setattr(events,'log_runtime_event',fail_receipt)
        if failure == 'event_receipt_schema_unavailable':
            assert not legacy_gift_for_private_actor('legacysecret',actor,activate=True).ok
        else:
            with pytest.raises(RuntimeError,match=failure):
                legacy_gift_for_private_actor('legacysecret',actor,activate=True)
        _assert_legacy_intact()
    monkeypatch.setattr(events,'log_runtime_event',actual)
    assert legacy_gift_for_private_actor('legacysecret',actor,activate=True).ok
    with db() as conn:
        assert tuple(conn.execute('SELECT total_morning,total_evening FROM subscriptions WHERE user_id=?',(actor,)).fetchone()) == (5,5)


@pytest.mark.asyncio
@pytest.mark.parametrize('context',['group','registration-failed','linked'])
async def test_legacy_start_and_time_callback_use_private_canonical_route(context,monkeypatch):
    from handlers import start
    actor = 896883
    owner = register_user_entry(actor+1,platform='vk',external_user_id=str(actor+1)).user_id
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','off')
    if context=='linked':
        register_user_entry(actor,platform='telegram',external_user_id=str(actor))
        with db() as conn:
            conn.execute('UPDATE account_channel_identities SET account_id=?,verified_at=? WHERE platform=? AND external_user_id=?',
                         (owner,datetime.now(timezone.utc).isoformat(),'telegram',str(actor)))
    if context=='registration-failed':
        monkeypatch.setattr(start,'_register_user_entry_safe',lambda *_:None)
    _legacy_voucher(actor)
    answer = AsyncMock()
    menu = AsyncMock()
    monkeypatch.setattr(Message,'answer',answer)
    monkeypatch.setattr(start,'_open_main_menu_fail_open',menu)
    monkeypatch.setattr(gift_flow,'safe_answer_callback',AsyncMock())
    user = User(id=actor,is_bot=False,first_name='Synthetic')
    message = Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(id=actor if context!='group' else -10000,type='private' if context!='group' else 'group'),from_user=user,text='/start gift_legacysecret')
    await start.start_cmd(message)
    assert menu.await_count == 0
    if context!='linked':
        assert 'личного профиля' in answer.await_args.args[0] or 'подтвердить' in answer.await_args.args[0]
        _assert_legacy_intact()
        return
    assert answer.await_args.args[0] == gift_flow.GIFT_INTRO
    await gift_flow.gift_time(CallbackQuery(id='time',from_user=user,chat_instance='test',message=message,data='gift:time:legacysecret'))
    assert 'связанном профиле' in answer.await_args.args[0]
    assert 'reply_markup' not in answer.await_args.kwargs
    with db() as conn:
        assert tuple(conn.execute('SELECT user_id,total_morning,total_evening FROM subscriptions').fetchone()) == (owner,5,5)
