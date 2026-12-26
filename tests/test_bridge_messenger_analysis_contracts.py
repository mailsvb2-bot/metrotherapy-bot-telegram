"""Exercise real report presentation, empty states and user analysis routes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from datetime import datetime, timezone
import asyncio
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage
from handlers.admin_reports import messenger_overview as overview
from handlers.admin_inline_common import AdminCtx
from handlers.flow import analysis
from services import bg, charts, mood, settings as settings_service, state_ratings


@pytest.mark.asyncio
@pytest.mark.parametrize('populated',[False,True])
async def test_messenger_overview_reports_empty_or_real_dimensions(monkeypatch,populated):
    runtime={key:0 for key in ('total_profiles','linked_identities','bridge_links','confirmed_audio','pending_audio','audio_accesses','webhook_events')}
    stage={'waiting_pre':0,'waiting_post':0}; policy={}
    if populated:
        runtime.update(pending_audio=5,audio_accesses=2,platform_counts={'vk':3,'max':2})
        bucket={'pre_score':10,'audio_sent':8,'confirmed':5,'post_score':2}
        stage.update(per_platform={'vk':bucket,'max':{'pre_score':0,'audio_sent':0,'confirmed':0,'post_score':0}},per_slot={'morning':bucket},per_slot_platform={'morning':{'vk':bucket}},waiting_pre_by_slot={'morning':2},waiting_post_by_slot={'evening':3})
        policy={'timezone_counts':{'UTC':1,'Europe/Moscow':4},'fallback_pairs':{'vk→max':3},'fallback_by_slot':{'morning':3},'fallback_by_slot_platform':{'morning':{'vk→max':3}},'fallback_by_slot_platform_timezone':{'morning':{'vk→max':{'Europe/Moscow':3}}},'blocked_by_slot':{'evening':2},'blocked_by_slot_platform':{'evening':{'vk':2}},'blocked_by_slot_platform_timezone':{'evening':{'vk':{'Europe/Moscow':2}}},'blocked_by_timezone':{'Europe/Moscow':2}}
    monkeypatch.setattr(overview,'get_messenger_runtime_overview',lambda:runtime)
    monkeypatch.setattr(overview,'get_messenger_stage_overview',lambda:stage)
    monkeypatch.setattr(overview,'get_messenger_policy_overview',lambda:policy)
    edit=AsyncMock();monkeypatch.setattr(overview,'safe_edit',edit)
    ctx=AdminCtx(11001,{'admin'},None,True,None)
    assert await overview.run(None,None,ctx,None)
    report=edit.await_args.args[1]
    if populated:
        assert '0.40' in report and '10 → 8 → 5 → 2' in report
        assert 'просадка до выдачи аудио: -2' in report and 'просадка до подтверждения: -3' in report and 'просадка до post-score: -3' in report
        assert 'vk→max: 3' in report and 'Europe/Moscow: 2' in report
    else:
        assert '0.00' in report and 'пока нет данных' in report and 'пока нет fallback-переходов' in report


@pytest.fixture
def analysis_case(monkeypatch):
    msg=SimpleNamespace(chat=SimpleNamespace(id=11012),answer=AsyncMock(),edit_text=AsyncMock())
    bot=SimpleNamespace(send_message=AsyncMock(),send_photo=AsyncMock(return_value=SimpleNamespace(message_id=7)),edit_message_reply_markup=AsyncMock())
    cb=SimpleNamespace(message=msg,bot=bot,from_user=SimpleNamespace(id=11012),data='state:rate:7')
    monkeypatch.setattr(analysis,'_callback_message',lambda c:c.message)
    monkeypatch.setattr(analysis,'safe_answer_callback',AsyncMock())
    coroutines=[]
    class Collector:
        def create(self,coro):coroutines.append(coro)
    monkeypatch.setattr(bg,'tm',lambda:Collector())
    return cb,msg,bot,coroutines


@pytest.mark.asyncio
async def test_analysis_menu_actual_rating_and_invalid_callbacks(analysis_case):
    cb,msg,bot,_=analysis_case
    await analysis.settings_state(cb); await analysis.state_rate_menu(cb)
    await analysis.state_rate_click(cb)
    assert state_ratings.series(11012)[0]['rating']==7
    assert '7/10' in msg.edit_text.await_args.args[0]
    cb.data='state:rate:wrong'; await analysis.state_rate_click(cb)
    cb.data='state:rate'; await analysis.state_rate_click(cb)
    cb.data='state:rate:11'; await analysis.state_rate_click(cb)
    assert 'Не удалось сохранить' in msg.answer.await_args.args[0]
    assert len(state_ratings.series(11012))==1
    cb.message=None
    await analysis.settings_state(cb);await analysis.state_rate_menu(cb);await analysis.state_rate_click(cb)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['empty','today','yesterday','all','partial_error','runtime_error','network_error','markup_error'])
async def test_analysis_period_rendering_and_error_fallback(analysis_case,monkeypatch,kind):
    cb,msg,bot,coroutines=analysis_case
    cb.data='state:yesterday' if kind=='yesterday' else 'state:all' if kind=='all' else 'state:today'
    monkeypatch.setattr(settings_service,'get_user_tz',lambda uid:'Invalid/Zone' if kind=='all' else 'UTC')
    from datetime import timedelta
    day=(datetime.now(timezone.utc).date()-timedelta(days=int(kind=='yesterday'))).isoformat()
    if kind=='empty':
        monkeypatch.setattr(state_ratings,'series',lambda *a,**k:[]);monkeypatch.setattr(mood,'series',lambda *a,**k:[])
    else:
        monkeypatch.setattr(state_ratings,'series',lambda *a,**k:[{'rating':7}]);monkeypatch.setattr(mood,'series',lambda *a,**k:[{'day':day}])
    monkeypatch.setattr(charts,'plot_state_ratings',Mock(return_value=b'fixture-image'))
    monkeypatch.setattr(charts,'plot_mood',Mock(return_value=b'fixture-image'))
    monkeypatch.setattr(charts,'plot_overall',Mock(return_value=b'fixture-image'))
    if kind=='partial_error':charts.plot_overall.side_effect=ValueError('synthetic')
    if kind=='runtime_error':charts.plot_state_ratings.side_effect=RuntimeError('synthetic')
    if kind=='network_error':bot.send_photo.side_effect=TelegramNetworkError(SendMessage(chat_id=1,text='x'),'synthetic')
    if kind=='markup_error':bot.edit_message_reply_markup.side_effect=asyncio.TimeoutError()
    await analysis.state_period(cb); assert len(coroutines)==1; await coroutines.pop()
    if kind=='empty':
        assert 'Пока нет данных' in bot.send_message.await_args.args[1];bot.send_photo.assert_not_awaited()
    elif kind=='runtime_error':
        assert 'Не удалось построить' in bot.send_message.await_args.args[1];bot.send_photo.assert_not_awaited()
    elif kind=='network_error':bot.send_photo.assert_awaited_once()
    else:
        assert bot.send_photo.await_count==(3 if kind=='partial_error' else 4)
        bot.edit_message_reply_markup.assert_awaited_once()
        if kind=='markup_error': assert bot.send_message.await_args.args[1]=='⬇️'


@pytest.mark.asyncio
async def test_analysis_edit_duplicate_and_missing_bot(analysis_case):
    cb,msg,bot,_=analysis_case
    msg.edit_text.side_effect=TelegramBadRequest(SendMessage(chat_id=1,text='x'),'message is not modified')
    await analysis.safe_edit(msg,'text')
    msg.edit_text.side_effect=TelegramBadRequest(SendMessage(chat_id=1,text='x'),'other')
    with pytest.raises(TelegramBadRequest):await analysis.safe_edit(msg,'text')
    cb.bot=None;await analysis.state_period(cb)
    assert 'Не удалось построить' in msg.answer.await_args.args[0]
