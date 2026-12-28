"""Exercise legacy private sales and referral UX without external messaging."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio
import sqlite3
import pytest
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError, TelegramNotFound, TelegramRetryAfter, TelegramNetworkError
from aiogram.methods import SendMessage
from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import sales_desk_inputs as inputs
from handlers import share


@pytest.fixture
def sales_case():
    owner=AdminCtx(71201,{'admin'},None,True,None)
    outsider=AdminCtx(71202,{'support'},None,False,set())
    msg=SimpleNamespace(text='synthetic note',answer=AsyncMock(),bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7))))
    state=SimpleNamespace(clear=AsyncMock(),get_data=AsyncMock(return_value={'sales_lead_id':42}))
    return owner,outsider,msg,state


@pytest.mark.asyncio
@pytest.mark.parametrize('which',['note','message'])
async def test_sales_input_denied_missing_cancel(sales_case,monkeypatch,which):
    owner,outsider,msg,state=sales_case; handler=inputs.handle_note_input if which=='note' else inputs.handle_message_input
    prepare=Mock(side_effect=AssertionError('unexpected business mutation'))
    monkeypatch.setattr(inputs,'add_note' if which=='note' else 'prepare_sales_message',prepare)
    await handler(msg,state,outsider)
    assert 'Нет доступа' in msg.answer.await_args.args[0]
    state.get_data.return_value={}; await handler(msg,state,owner)
    assert 'потеряна' in msg.answer.await_args.args[0]
    state.get_data.return_value={'sales_lead_id':42}; msg.text='/cancel'
    await handler(msg,state,owner)
    assert 'отменен' in msg.answer.await_args.args[0]
    prepare.assert_not_called(); msg.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('exc,fragment',[(PermissionError(),'другому'),(ValueError('bad'),'bad'),(inputs.SalesDeskUnavailable(),'ещё не готов'),(RuntimeError(),'Не удалось'),(OSError(),'Не удалось'),(sqlite3.Error(),'Не удалось')])
async def test_sales_note_failure_response(sales_case,monkeypatch,exc,fragment):
    owner,_,msg,state=sales_case
    monkeypatch.setattr(inputs,'add_note',Mock(side_effect=exc))
    await inputs.handle_note_input(msg,state,owner)
    assert fragment in msg.answer.await_args.args[0]
    msg.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('exc,fragment',[(PermissionError(),'другому'),(ValueError('sales_message_empty'),'пустым'),(ValueError('sales_telegram_identity_missing'),'идентичность'),(ValueError('other'),'other'),(inputs.SalesDeskUnavailable(),'ещё не готов'),(RuntimeError(),'Не удалось'),(OSError(),'Не удалось'),(sqlite3.Error(),'Не удалось')])
async def test_sales_prepare_failure_never_sends(sales_case,monkeypatch,exc,fragment):
    owner,_,msg,state=sales_case
    monkeypatch.setattr(inputs,'prepare_sales_message',Mock(side_effect=exc))
    await inputs.handle_message_input(msg,state,owner)
    assert fragment in msg.answer.await_args.args[0]
    msg.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('exc,fragment',[(TelegramAPIError(SendMessage(chat_id=1,text='test'),'simulated'),'не подтвердил'),(asyncio.TimeoutError(),'таймаута'),(OSError(),'сетевой ошибки')])
async def test_sales_ambiguous_provider_never_retries(sales_case,monkeypatch,exc,fragment):
    owner,_,msg,state=sales_case
    monkeypatch.setattr(inputs,'prepare_sales_message',Mock(return_value={'outbox_id':5,'chat_id':123,'message_text':'synthetic'}))
    failed=Mock(); sent=Mock(); monkeypatch.setattr(inputs,'mark_sales_message_failed',failed); monkeypatch.setattr(inputs,'mark_sales_message_sent',sent)
    msg.bot.send_message.side_effect=exc
    await inputs.handle_message_input(msg,state,owner)
    msg.bot.send_message.assert_awaited_once_with(chat_id=123,text='synthetic')
    failed.assert_called_once(); assert failed.call_args.kwargs['outbox_id']==5
    sent.assert_not_called(); assert fragment in msg.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('exc',[None,sqlite3.Error(),RuntimeError(),OSError(),ValueError()])
async def test_sales_delivery_and_audit_finalization(sales_case,monkeypatch,exc):
    owner,_,msg,state=sales_case
    note=Mock(); monkeypatch.setattr(inputs,'add_note',note)
    await inputs.handle_note_input(msg,state,owner); note.assert_called_once_with(lead_id=42,actor_id=owner.uid,note_text='synthetic note',force_owner=True)
    assert 'сохранена' in msg.answer.await_args.args[0]
    monkeypatch.setattr(inputs,'prepare_sales_message',Mock(return_value={'outbox_id':5,'chat_id':123,'message_text':'synthetic'}))
    sent=Mock(side_effect=exc); monkeypatch.setattr(inputs,'mark_sales_message_sent',sent)
    await inputs.handle_message_input(msg,state,owner)
    sent.assert_called_once_with(outbox_id=5,provider_message_id=7)
    msg.bot.send_message.assert_awaited_once()
    assert ('журнал не подтвердил' if exc else 'записано в историю') in msg.answer.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize('exc',[sqlite3.Error(),RuntimeError(),OSError(),ValueError()])
async def test_sales_failure_audit_is_best_effort(monkeypatch,exc):
    failed=Mock(side_effect=exc); monkeypatch.setattr(inputs,'mark_sales_message_failed',failed)
    await inputs._mark_message_failed_best_effort(5,'test'); failed.assert_called_once_with(outbox_id=5,error_code='test')


@pytest.mark.asyncio
@pytest.mark.parametrize('error',[None,asyncio.TimeoutError(),TelegramForbiddenError(SendMessage(chat_id=1,text='test'),'test'),TelegramNotFound(SendMessage(chat_id=1,text='test'),'test'),TelegramRetryAfter(SendMessage(chat_id=1,text='test'),'test',1),TelegramNetworkError(SendMessage(chat_id=1,text='test'),'test'),TelegramAPIError(SendMessage(chat_id=1,text='test'),'test')])
async def test_share_delivers_to_at_most_one_even_on_provider_failure(error):
    bot=SimpleNamespace(send_message=AsyncMock(side_effect=error))
    assert await share._deliver_share_messages(bot,71211,[71212,71213],'synthetic') == (0 if error else 1)
    bot.send_message.assert_awaited_once_with(71212,'synthetic')


@pytest.mark.asyncio
async def test_share_pending_cancel_empty_and_successful_finalization(monkeypatch):
    from services.messenger.entrypoints import register_user_entry
    from services.referrals import read_referral_actor

    uid=71214
    monkeypatch.setenv("REFERRAL_CANONICAL_LINKS_ENABLED", "0")
    from config.settings import settings
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot")
    register_user_entry(uid, platform="telegram", external_user_id=str(uid))
    link=f"https://t.me/metrotherapybot?start=ref_{uid}"
    actor=read_referral_actor("telegram", str(uid))
    msg=SimpleNamespace(from_user=SimpleNamespace(id=uid,full_name='Synthetic',is_bot=False),
                        chat=SimpleNamespace(type="private",id=uid),users_shared=SimpleNamespace(request_id=1,users=[]),
                        answer=AsyncMock(),bot=SimpleNamespace(send_message=AsyncMock()))
    monkeypatch.setattr(share,'kb_main_async',AsyncMock(return_value=None)); log=Mock(); monkeypatch.setattr(share,'log_event',log)
    await share.users_shared(msg); msg.answer.assert_not_awaited()
    share.set_pending(uid,'share',{'link':'https://example.invalid','text':'{link}','from_name':'Synthetic',
                                 "actor":actor,"payload":f"ref_{uid}","request_id":1})
    await share.users_shared(msg)
    assert 'Не удалось получить' in msg.answer.await_args_list[0].args[0]
    assert share.peek_pending(uid) is None
    await share.cancel(msg); before=msg.answer.await_count
    share.set_pending(uid,'share',{'link':'https://example.invalid','text':'test',"actor":actor})
    await share.cancel(msg); assert msg.answer.await_count==before+2
    await share._finalize_share_delivery(msg,actor,f'ref_{uid}',[71215],'synthetic',link)
    msg.bot.send_message.assert_awaited_once_with(71215,'synthetic')
    assert 'Рекомендация отправлена' in msg.answer.await_args.args[0]
    msg.bot.send_message.side_effect=asyncio.TimeoutError()
    await share._finalize_share_delivery(msg,actor,f'ref_{uid}',[71215],'synthetic',link)
    assert 'Отправьте ссылку вручную' in msg.answer.await_args.args[0]
