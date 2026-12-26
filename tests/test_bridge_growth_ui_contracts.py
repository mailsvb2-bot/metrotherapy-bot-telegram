"""Guarded Apply callbacks present explicit authorization and uncertain provider outcomes."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import pytest
from aiogram.types import Message, Chat
from handlers.admin_inline_common import AdminCtx
from handlers.admin_reports import growth_autopilot as ui
from services import growth_apply_gateway as gateway


def test_guarded_apply_callback_validation():
    assert ui._card_id_from_callback('unexpected') is None
    assert ui._card_id_from_callback('admin:growth:autopilot:action:') is None
    assert ui._card_id_from_callback('admin:growth:autopilot:action:card')=='card'
    assert ui._card_id_from_callback('admin:growth:autopilot:action:card:all')=='card'
    assert ui._request_id_from_callback('admin:x:req:42:today')==42
    assert ui._request_id_from_callback('admin:x:prep:approve:42:today')==42
    for callback in ('bad','req','req:invalid','prep:approve'):
        with pytest.raises(ValueError):ui._request_id_from_callback(callback)
    assert ui._decision_from_callback('x:prep:approve:42')=='approve'
    assert ui._decision_from_callback('x:prep:reject:42')=='reject'
    for callback in ('bad','prep','prep:unknown'):
        with pytest.raises(ValueError):ui._decision_from_callback(callback)
    assert ui._token_from_callback('x:confirm:abc:today','confirm')=='abc'
    for callback in ('bad','x:confirm'):
        with pytest.raises(ValueError):ui._token_from_callback(callback,'confirm')
    assert ui._apply_kb('week',{'latest':[{'id':42,'action_type':'preview','status':'pending'}]}).inline_keyboard[0][0].callback_data.endswith(':42:week')
    preview={'request':{'id':42},'can_approve':True,'can_reject':True,'can_execute_campaign':True}
    controls=ui._request_kb('today',preview,can_review=True)
    assert any('prep:approve' in b.callback_data for row in controls.inline_keyboard for b in row)
    assert all('prep:' not in b.callback_data for row in ui._request_kb('today',preview,can_review=False).inline_keyboard for b in row)
    assert 'ОТКЛОНИТЬ' in ui._confirmation_text({'decision':'reject'})
    assert 'ОДОБРИТЬ' in ui._confirmation_text({'decision':'approve'})
    assert 'dispatch_allowed' in ui._request_text({'request':{'id':42}})


@pytest.fixture
def campaign_ui(monkeypatch):
    owner=AdminCtx(11001,{'admin'},None,True,None)
    message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=11001,type='private'))
    cb=SimpleNamespace(message=message); data={}
    async def update(values):data.update(values)
    async def get():return dict(data)
    state=SimpleNamespace(update_data=update,get_data=get)
    edit=AsyncMock();answer=AsyncMock();failure=AsyncMock()
    monkeypatch.setattr(ui,'safe_edit',edit);monkeypatch.setattr(ui,'safe_answer_callback',answer);monkeypatch.setattr(ui,'_alert_failure',failure)
    monkeypatch.setattr(ui,'token_hex',lambda _n:'sample');monkeypatch.setattr(ui,'time',lambda:1000)
    execute=Mock(side_effect=AssertionError('unexpected provider execution'))
    monkeypatch.setattr(gateway,'execute_campaign_change',execute)
    return owner,cb,state,data,edit,answer,failure,execute


@pytest.mark.asyncio
async def test_campaign_confirmation_bound_to_exact_private_actor(campaign_ui,monkeypatch):
    owner,cb,state,data,edit,answer,failure,execute=campaign_ui
    cb.message=SimpleNamespace(chat=SimpleNamespace(type='group'))
    assert await ui._handle_campaign_execution(cb,state,owner,'x:run:42')
    assert 'личном' in answer.await_args.args[1];execute.assert_not_called()
    cb.message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=11001,type='private'))
    await ui._handle_campaign_execution(cb,state,owner,'x:go:42:bad')
    failure.assert_awaited();execute.assert_not_called()
    view={'campaign_id':None,'draft_name':'synthetic','start_date':'2026-01-02','ad_id':4,'placement':'network','bid_ceiling_minor':100,'ad_draft':None,'creative_job_id':1,'rendered_image':{'pack_id':'p','format_id':'f'},'rendered_video':{'pack_id':'v','format_id':'f'},'video_id':'future','account':'fixture','action':'creative_upload_video','previous_weekly_minor':100,'weekly_budget_minor':200}
    monkeypatch.setattr(gateway,'preview_campaign_execution',Mock(return_value=view))
    assert await ui._handle_campaign_execution(cb,state,owner,'x:run:42')
    assert 'только загрузка видео' in edit.await_args.args[1] and 'synthetic' in edit.await_args.args[1]
    pending=data[ui._CAMPAIGN_EXECUTION_KEY]
    assert pending[:4]==[owner.uid,42,7,'sample']
    execute.assert_not_called()
    monkeypatch.setattr(ui,'time',lambda:1201)
    await ui._handle_campaign_execution(cb,state,owner,'x:go:42:sample');execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize('result,fragment',[
    ({'status':'verified','moderation':'ACCEPTED'},'Показы не подтверждены'),({'status':'verified','ad_draft_ready':True,'group_id':3,'ad_id':4},'Модерация и показы не запускались'),({'status':'verified','video_uploaded':True,'video_upload':True,'campaign_id':5},'Видео готово'),({'status':'unknown','video_upload':True},'Не подтверждено'),({'status':'blocked','video_upload_status':'ERROR'},'Прикрепление невозможно'),({'status':'verified','video_attached':True,'ad_id':4},'Видео прикреплено'),({'status':'verified','image_attached':True,'ad_id':4},'Изображение прикреплено'),({'status':'verified','draft':True,'campaign_id':5},'выключенный черновик'),({'status':'blocked','reason':'synthetic'},'не выполнено')])
async def test_campaign_receipt_reports_only_confirmed_outcome(campaign_ui,result,fragment):
    owner,cb,state,data,edit,answer,failure,execute=campaign_ui
    data[ui._CAMPAIGN_EXECUTION_KEY]=[owner.uid,42,7,'sample',1120]
    execute.side_effect=None;execute.return_value=result
    assert await ui._handle_campaign_execution(cb,state,owner,'x:go:42:sample')
    execute.assert_called_once_with(request_id=42,actor=owner.uid)
    assert fragment in edit.await_args.args[1]
    assert data[ui._CAMPAIGN_EXECUTION_KEY] is None
    await ui._handle_campaign_execution(cb,state,owner,'x:go:42:sample')
    execute.assert_called_once_with(request_id=42,actor=owner.uid)
