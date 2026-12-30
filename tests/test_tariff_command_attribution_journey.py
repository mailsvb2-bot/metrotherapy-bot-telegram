"""Synthetic local regression: actual successful tariff UI must feed all three direct cohorts."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message, Chat, User

from handlers import payments
from runtime.messenger_senders import MaxBotSender, VkBotSender
from services import growth_click_tracking as growth, sales_desk
from services.admin_ad_links import create_ad_link
from services.db import db
from services.funnel_analytics import direct_entry_breakdown
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.messenger import reply_dispatcher
from services.messenger.entrypoints import register_user_entry
from services.messenger.text_ui_router import handle_incoming_text
from test_growth_direct_bot_journey import direct_settings, _token  # noqa:F401


@pytest.mark.asyncio
async def test_successful_tariff_screen_command_has_same_direct_cohort_evidence(direct_settings, monkeypatch):
    actors={'telegram':894901,'vk':894902,'max':894903}
    accounts={channel:register_user_entry(actor,platform=channel,external_user_id=str(actor)).user_id
              for channel,actor in actors.items()}
    link=create_ad_link('yandex_direct',campaign='synthetic_native_tariff',creative='fixture')
    for channel, uid in accounts.items():
        prompt=growth.handle_direct_measurement_entry(uid,platform=channel,payload='acq_'+link['payload'])
        assert 'включён' in growth.handle_direct_measurement_entry(uid,platform=channel,payload=_token(prompt))
    monkeypatch.setattr('requests.sessions.Session.request',lambda *a,**k:pytest.fail('external HTTP'))
    monkeypatch.setattr('aiohttp.ClientSession._request',lambda *a,**k:pytest.fail('external HTTP'))
    async def vk_method(self,method,params):
        assert method=='messages.send'
        return {'response':99}
    def max_request(*args,**kwargs):
        return {'message':{'body':{'mid':'test-message'}}}
    monkeypatch.setattr(VkBotSender,'_vk_method',vk_method)
    monkeypatch.setattr('runtime.messenger_max_sender.json_request',max_request)
    monkeypatch.setattr(reply_dispatcher,'VkBotSender',lambda:VkBotSender(token='test-token'))
    monkeypatch.setattr(reply_dispatcher,'MaxBotSender',lambda:MaxBotSender(token='test-token'))
    for channel in ('vk','max'):
        uid,replies=handle_incoming_text(actors[channel],platform=channel,external_user_id=str(actors[channel]),text='pay')
        assert uid==accounts[channel]
        assert replies[0].meta['commercial_surface']=='package_checkout'
        await reply_dispatcher.send_reply_bundle(channel,str(actors[channel]),uid,replies)
    actor=actors['telegram']
    message=Message(message_id=1,date=datetime.now(timezone.utc),chat=Chat(id=actor,type='private'),from_user=User(id=actor,is_bot=False,first_name='Synthetic'),text='/subscribe')
    answer=AsyncMock(return_value=message)
    monkeypatch.setattr(Message,'answer',answer)
    await payments._cmd_subscribe(message)
    assert 'Тарифы' in answer.await_args.args[0]
    assert answer.await_args.kwargs['reply_markup'].inline_keyboard
    result=run_event_conversion_bridge_once(batch_size=500)
    assert not result.error
    report=direct_entry_breakdown()
    assert report['complete']
    assert all(report['platforms'][channel]['starts']==1 for channel in actors)
    assert all(report['platforms'][channel]['paid']==0 for channel in actors)
    sales_desk.sync_sales_leads()
    stages={row['user_id']:row['stage'] for row in sales_desk.sales_desk_snapshot(sync=False)['leads']}
    with db() as conn:
        assert conn.execute('SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0').fetchone()[0]==0
        events={channel:conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='sub_menu_open'",(uid,)).fetchone()[0] for channel,uid in accounts.items()}
    print('tariff events',events,'cohort tariff opens',{k:v['tariff_open'] for k,v in report['platforms'].items()},'operational stages',{k:stages.get(v) for k,v in accounts.items()})
    assert {k:v['tariff_open'] for k,v in report['platforms'].items()}==dict.fromkeys(actors,1)
    assert {k:stages.get(v) for k,v in accounts.items()}==dict.fromkeys(actors,'qualified')


@pytest.mark.asyncio
async def test_linked_telegram_command_and_callback_log_canonical_receipt(direct_settings, monkeypatch):
    from services.messenger.bridge import issue_bridge_token
    from aiogram.types import CallbackQuery

    actor=895001
    owner=register_user_entry(895002,platform='max',external_user_id='895002').user_id
    token=issue_bridge_token(owner,target_platform='telegram',created_from_platform='max',created_from_external_user_id='895002')
    assert register_user_entry(actor,platform='telegram',external_user_id=str(actor),start_payload='bridge_'+token).user_id==owner
    link=create_ad_link('yandex_direct',campaign='linked_tariff_fixture',creative='fixture')
    prompt=growth.handle_direct_measurement_entry(owner,platform='telegram',payload='acq_'+link['payload'])
    assert 'включён' in growth.handle_direct_measurement_entry(owner,platform='telegram',payload=_token(prompt))
    user=User(id=actor,is_bot=False,first_name='Synthetic')
    message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type='private'),from_user=user,text='/subscribe')
    monkeypatch.setattr(Message,'answer',AsyncMock(return_value=message))
    monkeypatch.setattr(Message,'edit_text',AsyncMock(return_value=message))
    monkeypatch.setattr('handlers.payments.safe_answer_callback',AsyncMock())
    await payments._cmd_subscribe(message)
    await payments._sub_menu(CallbackQuery(id='test',from_user=user,message=message,chat_instance='test',data='sub:menu'))
    with db() as conn:
        rows=conn.execute("SELECT user_id,name,source,meta FROM events WHERE name IN ('view_tariffs','sub_menu_open') ORDER BY id").fetchall()
        assert [(row['user_id'],row['name'],row['source']) for row in rows] == [(owner,'view_tariffs','telegram'),(owner,'sub_menu_open','telegram')]*2
        assert all('package_checkout' in row['meta'] and 'linked_tariff_fixture' not in row['meta'] for row in rows)
    assert not run_event_conversion_bridge_once().error
    assert direct_entry_breakdown()['platforms']['telegram']['tariff_open']==1
    sales_desk.sync_sales_leads()
    assert next(row for row in sales_desk.sales_desk_snapshot(sync=False)['leads'] if row['user_id']==owner)['stage']=='qualified'


@pytest.mark.asyncio
@pytest.mark.parametrize('context',['failed-send','ambiguous-receipt','wrong-chat','zero-message','group','storage-failure','binding-revoked'])
async def test_tariff_receipt_requires_success_and_current_actor(context,monkeypatch):
    from services import events
    actor=895003
    register_user_entry(actor,platform='telegram',external_user_id=str(actor))
    user=User(id=actor,is_bot=False,first_name='Synthetic')
    message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor if context!='group' else -100,type='private' if context!='group' else 'group'),from_user=user,text='/subscribe')
    async def accepted(*args,**kwargs):
        if context=='failed-send':
            raise OSError('synthetic transport failure')
        if context=='ambiguous-receipt':
            return True
        if context=='wrong-chat':
            return Message(message_id=8,date=datetime.now(timezone.utc),chat=Chat(id=actor+1,type='private'))
        if context=='zero-message':
            return Message(message_id=0,date=datetime.now(timezone.utc),chat=Chat(id=actor,type='private'))
        if context=='binding-revoked':
            with db() as conn:
                conn.execute("UPDATE accounts SET status='inactive' WHERE account_id=?",(actor,))
        return message
    answer=AsyncMock(side_effect=accepted)
    monkeypatch.setattr(Message,'answer',answer)
    if context=='storage-failure':
        original=events.log_runtime_event
        def fail_second(*args,**kwargs):
            if kwargs.get('event_type')=='sub_menu_open':
                raise OSError('synthetic telemetry failure')
            original(*args,**kwargs)
        monkeypatch.setattr(events,'log_runtime_event',fail_second)
    if context=='failed-send':
        with pytest.raises(OSError,match='synthetic transport failure'):
            await payments._cmd_subscribe(message)
    else:
        await payments._cmd_subscribe(message)
    assert answer.await_count == (0 if context=='group' else 1)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name IN ('view_tariffs','sub_menu_open')",(actor,)).fetchone()[0]==0
