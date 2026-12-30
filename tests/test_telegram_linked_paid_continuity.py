"""Synthetic actual Telegram/VK/MAX paid-route continuity at canonical ownership."""
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, User

from handlers import audio as audio_handler, messenger_audio, post_chart
from handlers.mood_flow import done, ratings
from core.engine import Engine
from services.accounts.identity import ensure_account
from services.accounts.audio_progress import get_audio_state
from services.audio_anchor import AnchoredAudio
from services.db import db
from services.messenger import audio_progress
from services.messenger.audio_delivery import send_next_audio_to_user
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.messenger.outbound import SenderRegistry
from services.messenger.text_ui_router import handle_incoming_text
from services.mood import get_session
from services.mood_text_flow import complete_pre_score_and_send
from services.practice_tokens import get_delivery_mode, get_wallet, grant_tokens


def _linked_accounts():
    vk_actor, tg_actor, max_actor = 894801, 894802, 894803
    owner = register_user_entry(vk_actor, platform='vk', external_user_id=str(vk_actor)).user_id
    for platform, actor in [('telegram', tg_actor), ('max', max_actor)]:
        token = issue_bridge_token(owner, target_platform=platform, created_from_platform='vk', created_from_external_user_id=str(vk_actor))
        assert register_user_entry(actor, platform=platform, external_user_id=str(actor), start_payload='bridge_'+token).user_id == owner
    return owner, vk_actor, tg_actor, max_actor


def _message(actor, bot, *, private=True):
    return Message.model_validate({'message_id':1,'date':datetime.now(timezone.utc),
        'chat':{'id':actor if private else -100,'type':'private' if private else 'group'},
        'from':{'id':actor,'is_bot':False,'first_name':'Synthetic'},'text':'/continue'}, context={'bot':bot})


def _callback(actor, bot, data, *, private=True):
    return CallbackQuery.model_validate({'id':'synthetic','from':{'id':actor,'is_bot':False,'first_name':'Synthetic'},
        'chat_instance':'synthetic','message':_message(actor,bot,private=private).model_dump(by_alias=True),'data':data}, context={'bot':bot})


def _catalog(monkeypatch, tmp_path):
    path=tmp_path/'01.ogg'
    path.write_bytes(b'synthetic non-media fixture; network transport replaced')
    item=audio_progress.AudioProgressItem(ordinal=1,anchor=1,title='Synthetic fixture',path=path)
    monkeypatch.setattr(audio_progress,'list_full_series',lambda:[item])
    from services import mood_text_flow_core
    monkeypatch.setattr(mood_text_flow_core,'get_by_anchor',lambda anchor: AnchoredAudio(1,path,'Synthetic fixture') if anchor==1 else None)
    return item


@pytest.mark.asyncio
async def test_linked_telegram_paid_journey_uses_owner_wallet_and_external_delivery(monkeypatch,tmp_path):
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','hard')
    owner,vk_actor,tg_actor,max_actor=_linked_accounts()
    grant_tokens(owner,package_id='synthetic-audit',amount=5,provider='manual',source='fixture-only')
    _catalog(monkeypatch,tmp_path)
    for channel,actor in [('vk',vk_actor),('max',max_actor)]:
        uid,replies=handle_incoming_text(actor,platform=channel,external_user_id=str(actor),text='/continue')
        assert uid==owner and replies[0].meta['stage']=='pre'
    answer, photo, send_audio = AsyncMock(), AsyncMock(), AsyncMock(return_value=SimpleNamespace(message_id=3))
    monkeypatch.setattr(Message,'answer',answer)
    monkeypatch.setattr(Message,'answer_photo',photo)
    monkeypatch.setattr('services.fast_send_audio.send_audio_cached',send_audio)
    monkeypatch.setattr(ratings,'decide_support_pre',lambda **_:None)
    for module in (audio_handler,ratings,done,post_chart):
        monkeypatch.setattr(module,'safe_answer_callback',AsyncMock())
    bot=Bot(token='000000:TEST')
    try:
        await messenger_audio.continue_audio(_message(tg_actor,bot))
        assert 'Следующая практика' in answer.await_args.args[0]
        with db() as conn:
            sid=conn.execute('SELECT id FROM mood_sessions WHERE user_id=?',(owner,)).fetchone()[0]
        await ratings.mood_answer(_callback(tg_actor,bot,f'mood:pre:{sid}:0'))
        send_audio.assert_awaited_once()
        assert send_audio.await_args.args[1] == tg_actor
        assert get_session(sid).audio_sent==1 and get_wallet(owner).available_tokens==4
        await ratings.mood_answer(_callback(tg_actor,bot,f'mood:pre:{sid}:0'))
        send_audio.assert_awaited_once()
        await done.mood_done(_callback(tg_actor,bot,f'mood:done:{sid}'))
        await done.mood_done(_callback(tg_actor,bot,f'mood:done:{sid}'))
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs WHERE user_id=? AND job_type='post_prompt'",(owner,)).fetchone()[0]==1
        scheduler_bot=SimpleNamespace(send_message=AsyncMock())
        await Engine()._post_prompt(scheduler_bot,owner,{'session_id':sid})
        await Engine()._post_prompt(scheduler_bot,owner,{'session_id':sid})
        scheduler_bot.send_message.assert_awaited_once()
        assert scheduler_bot.send_message.await_args.args[0]==tg_actor
        await ratings.mood_answer(_callback(tg_actor,bot,f'mood:post:{sid}:1'))
        assert get_session(sid).post_score==1
        await messenger_audio.audio_progress(_message(tg_actor,bot))
        assert '№1' in answer.await_args.args[0]
        await messenger_audio.audio_history(_message(tg_actor,bot))
        assert 'История' in answer.await_args.args[0] or 'Последние шаги' in answer.await_args.args[0]
        await audio_handler.practice_rhythm_set(_callback(tg_actor,bot,'practice:rhythm:set:both'))
        assert get_delivery_mode(owner)=='both'
        monkeypatch.setattr(post_chart,'build_vk_mood_progress_chart_snapshot',lambda uid: SimpleNamespace(data=b'synthetic chart fixture',filename='fixture.png') if uid==owner else None)
        await post_chart.post_score_chart(_callback(tg_actor,bot,f'post:chart:{sid}'))
        photo.assert_awaited_once()
        await messenger_audio.switch_channel(_message(tg_actor,bot))
        with db() as conn:
            assert conn.execute('SELECT COUNT(*) FROM practice_wallets WHERE user_id=?',(tg_actor,)).fetchone()[0]==0
            assert conn.execute('SELECT COUNT(*) FROM mood_sessions WHERE user_id=?',(tg_actor,)).fetchone()[0]==0
            token=conn.execute("SELECT account_id,created_from_platform,created_from_external_user_id FROM user_channel_bridge_tokens WHERE created_from_platform='telegram' AND created_from_external_user_id=?",(str(tg_actor),)).fetchone()
            assert tuple(token[i] for i in range(3))==(owner,'telegram',str(tg_actor))
    finally:
        await bot.session.close()


@pytest.mark.asyncio
async def test_stale_telegram_binding_blocks_pre_score_and_pending_audio_without_charge(monkeypatch,tmp_path):
    from services.messenger.outbound import UnsupportedMessengerDelivery
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','hard')
    owner,_,tg_actor,_=_linked_accounts()
    grant_tokens(owner,package_id='synthetic-audit',amount=5,provider='manual',source='fixture-only')
    _catalog(monkeypatch,tmp_path)
    _,replies=handle_incoming_text(tg_actor,platform='telegram',external_user_id=str(tg_actor),text='/continue')
    sid=int(replies[0].meta['session_id'])
    with db() as conn:
        conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform='telegram'",(owner,))
    with pytest.raises(UnsupportedMessengerDelivery):
        await complete_pre_score_and_send(owner,platform='telegram',score=0,senders=SenderRegistry(),telegram_bot=object(),session_id=sid,expected_external_user_id=str(tg_actor))
    with pytest.raises(UnsupportedMessengerDelivery):
        await send_next_audio_to_user(owner,senders=SenderRegistry(),telegram_bot=object(),target_platform='telegram',expected_external_user_id=str(tg_actor))
    assert get_wallet(owner).available_tokens==5 and get_session(sid).pre_score is None
    assert get_session(sid).audio_sent==0


@pytest.mark.asyncio
async def test_private_actor_rejects_group_and_stale_scheduler_binding(monkeypatch,tmp_path):
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','hard')
    owner,_,tg_actor,_=_linked_accounts()
    grant_tokens(owner,package_id='synthetic-audit',amount=5,provider='manual',source='fixture-only')
    _catalog(monkeypatch,tmp_path)
    answer=AsyncMock()
    monkeypatch.setattr(Message,'answer',answer)
    bot=Bot(token='000000:TEST')
    try:
        await messenger_audio.continue_audio(_message(tg_actor,bot,private=False))
        answer.assert_not_awaited()
        with db() as conn:
            assert conn.execute('SELECT COUNT(*) FROM mood_sessions').fetchone()[0]==0
        from services.mood import create_session, mark_audio_sent, set_pre
        sid=create_session(owner,kind='work',source='settings',day='2026-01-01',anchor_id=1)
        set_pre(sid,0); mark_audio_sent(sid)
        with db() as conn:
            conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform='telegram'",(owner,))
        sender=SimpleNamespace(send_message=AsyncMock())
        await Engine()._post_prompt(sender,owner,{'session_id':sid})
        sender.send_message.assert_not_awaited()
    finally:
        await bot.session.close()


def test_canonical_audio_progress_never_resolves_foreign_numeric_alias():
    from services.accounts.identity import AccountIdentityConflict
    uid=895100
    ensure_account(uid)
    foreign=register_user_entry(uid,platform='vk',external_user_id=str(uid)).user_id
    item=audio_progress.AudioProgressItem(ordinal=1,anchor=3,title='Synthetic',path=Path('fixture.opus'))
    audio_progress.record_audio_delivery(uid,item=item,platform='telegram')
    assert get_audio_state(uid).last_completed_audio_no==3
    assert get_audio_state(foreign).last_completed_audio_no == 0
    ambiguous=895101
    for channel in ('vk','max'):
        register_user_entry(ambiguous,platform=channel,external_user_id=str(ambiguous))
    with pytest.raises(AccountIdentityConflict):
        audio_progress.record_audio_delivery(ambiguous,item=item,platform='telegram')
    with db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM user_audio_progress WHERE user_id=?',(ambiguous,)).fetchone()[0]==0


@pytest.mark.asyncio
@pytest.mark.parametrize('flow',['pre','pending'])
async def test_route_revoked_during_reservation_releases_without_sending(flow,monkeypatch,tmp_path):
    from importlib import reload

    from services.messenger.outbound import UnsupportedMessengerDelivery
    from services import mood_text_flow_core
    from services.messenger import audio_delivery

    # Earlier identity tests deliberately reload the outbound module. Rebind
    # the dependent production owner as a coherent module generation before
    # testing its exact exception and rollback contract.
    if mood_text_flow_core.UnsupportedMessengerDelivery is not UnsupportedMessengerDelivery:
        reload(mood_text_flow_core)
    assert mood_text_flow_core.UnsupportedMessengerDelivery is UnsupportedMessengerDelivery
    monkeypatch.setenv('TOKEN_ENFORCEMENT_MODE','hard')
    owner,_,tg_actor,_=_linked_accounts()
    grant_tokens(owner,package_id='synthetic-audit',amount=5,provider='manual',source='fixture-only')
    item=_catalog(monkeypatch,tmp_path)
    send=AsyncMock()
    monkeypatch.setattr('services.fast_send_audio.send_audio_cached',send)
    monkeypatch.setattr(audio_delivery,'_send_telegram_audio',send)
    module = mood_text_flow_core if flow=='pre' else audio_delivery
    original=module.check_and_reserve_for_audio
    def reserve_and_revoke(*args,**kwargs):
        decision=original(*args,**kwargs)
        assert decision.allowed
        with db() as conn:
            conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform='telegram'",(owner,))
        return decision
    monkeypatch.setattr(module,'check_and_reserve_for_audio',reserve_and_revoke)
    if flow=='pre':
        _,replies=handle_incoming_text(tg_actor,platform='telegram',external_user_id=str(tg_actor),text='/continue')
        sid=int(replies[0].meta['session_id'])
        with pytest.raises(UnsupportedMessengerDelivery):
            await complete_pre_score_and_send(owner,platform='telegram',score=0,senders=SenderRegistry(),telegram_bot=object(),session_id=sid,expected_external_user_id=str(tg_actor))
        assert get_session(sid).pre_score is None and get_session(sid).audio_sent==0
    else:
        monkeypatch.setattr(audio_delivery,'get_next_audio_item',lambda _uid:item)
        with pytest.raises(UnsupportedMessengerDelivery):
            await send_next_audio_to_user(owner,senders=SenderRegistry(),telegram_bot=object(),target_platform='telegram',expected_external_user_id=str(tg_actor))
    send.assert_not_awaited()
    wallet=get_wallet(owner)
    assert (wallet.available_tokens,wallet.reserved_tokens,wallet.used_tokens)==(5,0,0)


@pytest.mark.asyncio
async def test_revoked_link_during_chart_render_never_sends_chart(monkeypatch,tmp_path):
    from services.mood import create_session,set_pre,set_post
    owner,_,tg_actor,_=_linked_accounts()
    sid=create_session(owner,kind='work',source='manual',day='2026-01-01')
    set_pre(sid,0);set_post(sid,1)
    def chart_and_revoke(uid):
        assert uid==owner
        with db() as conn:
            conn.execute("UPDATE account_channel_identities SET verified_at=NULL WHERE account_id=? AND platform='telegram'",(owner,))
        return SimpleNamespace(data=b'synthetic chart fixture',filename='fixture.png')
    monkeypatch.setattr(post_chart,'build_vk_mood_progress_chart_snapshot',chart_and_revoke)
    monkeypatch.setattr(post_chart,'safe_answer_callback',AsyncMock())
    photo,answer=AsyncMock(),AsyncMock()
    monkeypatch.setattr(Message,'answer_photo',photo)
    monkeypatch.setattr(Message,'answer',answer)
    bot=Bot(token='000000:TEST')
    try:
        await post_chart.post_score_chart(_callback(tg_actor,bot,f'post:chart:{sid}'))
    finally:
        await bot.session.close()
    photo.assert_not_awaited()
    assert 'подтвердить' in answer.await_args.args[0]
