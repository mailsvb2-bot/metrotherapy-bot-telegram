"""Exact observed VK read envelope and single-flight protected refresh."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from types import SimpleNamespace
import time
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest

from services import growth_provider_readiness as readiness
from services import growth_vk_campaigns as vk
from services import growth_vk_oauth as oauth
from services.growth_yandex_oauth import OAuthBlocked
from services.growth_yandex_campaigns import CampaignBlocked


@pytest.fixture
def protected(monkeypatch, tmp_path):
    p = tmp_path / "vk-credentials.json"
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "1")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID", "42")
    monkeypatch.setenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", str(p))
    monkeypatch.setattr(readiness, "_require_provider_report", lambda uid: uid == 1)

    def write(*, near_expiry=False):
        p.write_text(json.dumps({"client_id": "fixture-client", "client_secret": "fixture-secret",
                                 "obtained_at": int(time.time()) - (86300 if near_expiry else 0),
                                 "tokens": {"access_token": "fixture-token", "refresh_token": "fixture-refresh",
                                            "token_type": "bearer", "expires_in": 86400, "scope": []}}))
        p.chmod(0o600)
    write()
    return p, write


def _response(body, status=200):
    raw = json.dumps(body).encode()
    return SimpleNamespace(status_code=status, iter_content=lambda **_: [raw[:10], raw[10:]], close=Mock())


def test_readonly_exact_account_and_inventory(protected, monkeypatch):
    p, _ = protected
    original = p.read_bytes()
    post = Mock(side_effect=AssertionError("no refresh while valid"))
    get = Mock(side_effect=[_response({"id": 42, "email": "private@example.invalid"}),
                            _response({"count": 1, "offset": 0, "items": [{"id": 11, "name": "private-campaign"}]})])
    monkeypatch.setattr(vk.requests,"get",get)
    monkeypatch.setattr(oauth.requests,"post",post)
    passive = readiness.build_provider_readiness_snapshot(1)
    assert passive["vk"]["state"] == "READ_ONLY_CONFIGURED" and passive["vk"]["campaigns"] is None
    get.assert_not_called()
    with pytest.raises(PermissionError):
        readiness.build_provider_readiness_snapshot(2,"vk_ads")
    result=readiness.build_provider_readiness_snapshot(1,"vk_ads")
    snapshot=result["vk"]
    assert snapshot["state"]=="READ_ONLY_VERIFIED" and snapshot["account_identity_verified"] and snapshot["campaigns"]==1
    assert snapshot["inventory_verified"] and not snapshot["contract_verified"] and not result["writes_authorized"]
    assert [x.args[0] for x in get.call_args_list]==["https://ads.vk.ru/api/v3/user.json","https://ads.vk.ru/api/v2/ad_plans.json"]
    assert get.call_args.kwargs["params"]=={"limit":100,"offset":0}
    for forbidden in ("private@example.invalid","private-campaign","fixture-token","fixture-secret"):
        assert forbidden not in readiness.format_provider_readiness(result)
    assert p.read_bytes()==original
    post.assert_not_called()
    with pytest.raises(CampaignBlocked): vk.require_verified_contract()


@pytest.mark.parametrize('bad',[{'count':2,'offset':0,'items':[{'id':11}]},
                                {'count':101,'offset':0,'items':[]},
                                {'count':2,'offset':0,'items':[{'id':11},{'id':11}]},
                                {'count':1,'offset':1,'items':[{'id':11}]},
                                {'count':1,'offset':0,'items':[{'id':True}]}])
def test_unverified_partial_inventory_is_not_zero(protected,monkeypatch,bad):
    monkeypatch.setattr(vk.requests,'get',Mock(side_effect=[_response({'id':42}),_response(bad)]))
    row=readiness.build_provider_readiness_snapshot(1,'vk_ads')['vk']
    assert row['state']=='INVENTORY_UNVERIFIED' and row['campaigns'] is None and not row['inventory_verified']


def test_foreign_account_and_revoked_owner_do_not_read_more(protected,monkeypatch):
    get=Mock(return_value=_response({'id':99})); monkeypatch.setattr(vk.requests,'get',get)
    assert readiness.build_provider_readiness_snapshot(1,'vk_ads')['vk']['state']=='ACCOUNT_UNVERIFIED'
    get.assert_called_once()
    enabled=True
    def revoke(*args,**kwargs):
        nonlocal enabled
        enabled=False
        return _response({'id':42})
    monkeypatch.setattr(readiness,'_require_provider_report',lambda uid:uid==1 and enabled)
    get=Mock(side_effect=revoke);monkeypatch.setattr(vk.requests,'get',get)
    with pytest.raises(PermissionError): readiness.build_provider_readiness_snapshot(1,'vk_ads')
    get.assert_called_once()


def test_refresh_single_flight_and_durable_token(protected,monkeypatch):
    p,write=protected;write(near_expiry=True)
    transport=Mock(return_value=_response({'access_token':'next-token','refresh_token':'next-refresh','token_type':'Bearer','expires_in':'86400'}))
    monkeypatch.setattr(oauth.requests,'post',transport)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results=list(pool.map(lambda _:oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None),range(8)))
    assert all(r.access_token=='next-token' for r in results)
    transport.assert_called_once()
    args=transport.call_args
    assert args.args==('https://ads.vk.ru/api/v2/oauth2/token.json',)
    assert args.kwargs['data']=={'grant_type':'refresh_token','refresh_token':'fixture-refresh','client_id':'fixture-client','client_secret':'fixture-secret'}
    assert args.kwargs['allow_redirects'] is False
    assert oauth.load_vk_oauth().refresh_token=='next-refresh' and (p.stat().st_mode & 0o777)==0o600
    assert not Path(str(p)+'.refresh').exists()



def test_concurrent_explicit_refresh_waits_for_inflight_marker(protected,monkeypatch):
    p,write=protected;write(near_expiry=True)
    dispatched,released=Event(),Event()
    def transport(*args,**kwargs):
        dispatched.set()
        assert released.wait(5)
        return _response({'access_token':'next-token','refresh_token':'next-refresh','token_type':'bearer','expires_in':86400})
    post=Mock(side_effect=transport);monkeypatch.setattr(oauth.requests,'post',post)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first=pool.submit(oauth.load_vk_oauth,refresh_if_expiring=True,authorize=lambda:None)
        assert dispatched.wait(5) and Path(str(p)+'.refresh').exists()
        entered=Event()
        def second_authorized(): entered.set()
        second=pool.submit(oauth.load_vk_oauth,refresh_if_expiring=True,authorize=second_authorized)
        assert entered.wait(5)
        try:
            assert not second.done()
        finally:
            released.set()
        assert first.result(timeout=5).access_token==second.result(timeout=5).access_token=='next-token'
    post.assert_called_once()
    assert not Path(str(p)+'.refresh').exists()

def test_lost_refresh_never_retries_and_never_uses_old_token(protected,monkeypatch):
    p,write=protected;write(near_expiry=True); before=p.read_bytes()
    transport=Mock(side_effect=oauth.requests.Timeout('private'))
    monkeypatch.setattr(oauth.requests,'post',transport)
    for _ in range(2):
        with pytest.raises(OAuthBlocked,match='refresh_outcome_ambiguous'):
            oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None)
    transport.assert_called_once(); assert p.read_bytes()==before
    assert Path(str(p)+'.refresh').exists()


def test_refresh_revocation_saves_rotated_token_but_denies_reads(protected,monkeypatch):
    _,write=protected;write(near_expiry=True); active=True
    def rotate(*args,**kwargs):
        nonlocal active
        active=False
        return _response({'access_token':'next-token','refresh_token':'next-refresh','token_type':'bearer','expires_in':86400})
    def authorized():
        if not active: raise PermissionError('revoked')
    monkeypatch.setattr(oauth.requests,'post',rotate)
    with pytest.raises(PermissionError): oauth.load_vk_oauth(refresh_if_expiring=True,authorize=authorized)
    assert oauth.load_vk_oauth().access_token=='next-token'


def test_credentials_file_permissions_fail_closed(protected,monkeypatch):
    p,_=protected;p.chmod(0o644)
    get=Mock();post=Mock();monkeypatch.setattr(vk.requests,'get',get);monkeypatch.setattr(oauth.requests,'post',post)
    assert readiness.build_provider_readiness_snapshot(1,'vk_ads')['vk']['state']=='PROVIDER_UNAVAILABLE'
    get.assert_not_called();post.assert_not_called()


@pytest.mark.asyncio
async def test_telegram_adconnect_uses_same_readiness_owner(protected,monkeypatch):
    from handlers import admin
    monkeypatch.setattr(admin,'is_platform_admin',lambda uid:uid==1)
    calls=[]
    orig=readiness.build_provider_readiness_snapshot
    monkeypatch.setattr(readiness,'build_provider_readiness_snapshot',lambda uid,probe:(calls.append(probe) or orig(uid,'')))
    msg=SimpleNamespace(from_user=SimpleNamespace(id=1),chat=SimpleNamespace(type='private'),text='/adconnect vk',answer=AsyncMock())
    await admin.ad_connect_cmd(msg)
    assert calls==['vk_ads'] and '/adconnect vk' in msg.answer.await_args.args[0]
    msg.chat.type='group';await admin.ad_connect_cmd(msg);assert calls==['vk_ads']


def test_protected_path_alone_blocks_unverified_cross_provider_spend(monkeypatch):
    from services.growth_budget_reservations import unverified_provider_sources
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED", "0")
    monkeypatch.delenv("GROWTH_VK_ADS_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("GROWTH_VK_ADS_ACCOUNT_ID", raising=False)
    monkeypatch.setenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE", "/fixture/private.json")
    assert "vk_ads" in unverified_provider_sources()


def _account():
    return {'id':42,'currency':'RUB','account':{'id':73,'currency':'RUB','balance':'1500.00','currency_balance_hold':'0.00'}}


def test_exact_vk_nominal_balance_and_empty_report_are_not_funding_authority(protected,monkeypatch):
    get=Mock(side_effect=[_response(_account()),_response({'count':1,'offset':0,'items':[{'id':11}]}),
                          _response({'count':0,'offset':0,'items':[],'total':{'base':{'shows':0,'clicks':0,'spent':'0.00'}}})])
    monkeypatch.setattr(vk.requests,'get',get)
    result=readiness.build_provider_readiness_snapshot(1,'vk_report'); snapshot=result['vk']
    assert snapshot['balance']['amount_minor']==150000 and snapshot['balance']['held_minor']==0
    assert snapshot['balance']['financial_write_authorized'] is False
    assert snapshot['statistics']['state']=='NO_VERIFIED_ROWS'
    assert snapshot['statistics']['reported_spend_minor'] is None
    assert get.call_args_list[0].kwargs['params']=={'fields':'id,currency,account'}
    assert get.call_args.args[0]=='https://ads.vk.ru/api/v3/statistics/campaigns/day.json'
    assert get.call_args.kwargs['params']['id']=='11' and get.call_args.kwargs['params']['fields']=='base'
    assert 'расход не принят за ноль' in readiness.format_provider_readiness(result)


def test_report_requires_exact_account_inventory_and_consistent_totals():
    base={'shows':12,'clicks':2,'spent':'4.50'}
    body={'count':1,'offset':0,'items':[{'id':11,'user_id':42,'total':{'base':base}}], 'total':{'base':base}}
    args={'ids':frozenset({11}),'account_id':42,'since':'2026-12-19','until':'2026-12-25','currency':'RUB'}
    row=vk._report_summary(body,**args)
    assert row['state']=='PROVIDER_REPORTED_TOTALS' and row['reported_spend_minor']==450
    assert row['vat_included'] is None and row['fees_included'] is None and not row['spend_verified']
    for change in ({'count':2},{'offset':1},{'items':[{'id':12,'user_id':42,'total':{'base':base}}]},
                   {'items':[{'id':11,'user_id':43,'total':{'base':base}}]},
                   {'total':{'base':{**base,'spent':'5.50'}}}):
        assert vk._report_summary({**body,**change},**args)['reported_spend_minor'] is None
    assert vk._report_summary(body,**{**args,'currency':'USD'})['reported_spend_minor'] is None


@pytest.mark.parametrize('bad',[{'currency':'USD'},{'balance':'1.001'},{'balance':' 1.00'},{'id':False},
                                {'currency_balance_hold':'-1.00'},{'currency_balance_hold':'1e3'}])
def test_malformed_nominal_balance_not_authority(bad):
    row=_account();row['account'].update(bad);assert vk._nominal_balance(row) is None


def test_funding_view_can_explicitly_read_nominal_balance_but_never_topup(protected,monkeypatch):
    from services import admin_growth_funding_ui as funding
    monkeypatch.setattr('services.admin.is_platform_admin',lambda uid:uid==1)
    monkeypatch.setattr('services.growth_apply_gateway.require_campaign_operator',lambda uid,action:None)
    get=Mock(side_effect=[_response(_account()),_response({'count':1,'offset':0,'items':[{'id':11}]})]);monkeypatch.setattr(vk.requests,'get',get)
    passive=funding.read_funding_view(1);get.assert_not_called();assert passive['providers'][1]['balance'] is None
    result=funding.read_funding_view(1,probe_vk=True);assert result['providers'][1]['balance']['amount_minor']==150000
    assert not result['providers'][1]['verified'] and not result['autotopup_enabled']
    rendered=funding.format_funding_view(result);assert '1500.00 RUB' in rendered and 'Не подтверждение суммы для расходования' in rendered
    assert funding.read_funding_view(1)['providers'][1]['balance'] is None
    assert get.call_count==2


@pytest.mark.parametrize('bad_status,body,limit',[(302,{},100),(200,{'error':'fixture'},100),
                                                 (200,{'errors':[],'data':'x'*100},10),(200,[],100)])
def test_provider_response_boundary_always_closes(bad_status,body,limit):
    res=_response(body,bad_status)
    with pytest.raises(ValueError):oauth.read_vk_json(res,limit=limit)
    res.close.assert_called_once()


@pytest.mark.parametrize('bad', [0,-1,True,'0','86400.0','1e4',31536001])
def test_invalid_token_lifetimes_fail_closed(bad):
    with pytest.raises(OAuthBlocked):oauth._lifetime(bad)


@pytest.mark.parametrize('field,value',[('obtained_at',0),('obtained_at',2**62),('tokens',[]),('refresh_attempt_id','not-a-valid-id')])
def test_malformed_protected_file_no_network(protected,monkeypatch,field,value):
    p,_=protected;raw=json.loads(p.read_text());raw[field]=value;p.write_text(json.dumps(raw))
    post=Mock();monkeypatch.setattr(oauth.requests,'post',post)
    with pytest.raises(OAuthBlocked):oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None)
    post.assert_not_called()


def test_no_configuration_or_owner_refresh_is_not_dispatched(protected,monkeypatch):
    p,_=protected;post=Mock();monkeypatch.setattr(oauth.requests,'post',post)
    with pytest.raises(OAuthBlocked):oauth.load_vk_oauth(refresh_if_expiring=True)
    monkeypatch.delenv('GROWTH_VK_ADS_OAUTH_TOKEN_FILE')
    with pytest.raises(OAuthBlocked):oauth.load_vk_oauth()
    assert readiness.build_provider_readiness_snapshot(1,'vk_ads')['vk']['campaigns'] is None
    monkeypatch.setenv('GROWTH_VK_ADS_OAUTH_TOKEN_FILE',str(p))
    p.unlink()
    with pytest.raises(OAuthBlocked):oauth.load_vk_oauth()
    post.assert_not_called()


def test_completed_refresh_marker_reconciles_without_second_dispatch(protected,monkeypatch):
    p,_=protected;raw=json.loads(p.read_text());raw['refresh_attempt_id']='a'*32;p.write_text(json.dumps(raw))
    marker=Path(str(p)+'.refresh');marker.write_text(json.dumps({'attempt_id':'a'*32,'reason':'refresh_outcome_ambiguous'}));marker.chmod(0o600)
    post=Mock();monkeypatch.setattr(oauth.requests,'post',post)
    assert oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None).access_token=='fixture-token'
    assert not marker.exists();post.assert_not_called()
    marker.write_text(json.dumps({'attempt_id':'bad','reason':'other'}));marker.chmod(0o600)
    with pytest.raises(OAuthBlocked):oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None)
    post.assert_not_called()


def test_credential_config_changes_while_waiting_deny_refresh(protected,monkeypatch):
    p,write=protected;write(near_expiry=True); calls=0
    def authorized():
        nonlocal calls
        calls+=1
        if calls==2:monkeypatch.setenv('GROWTH_VK_ADS_OAUTH_TOKEN_FILE',str(p)+'-foreign')
    post=Mock();monkeypatch.setattr(oauth.requests,'post',post)
    with pytest.raises(OAuthBlocked,match='configuration_changed'):oauth.load_vk_oauth(refresh_if_expiring=True,authorize=authorized)
    post.assert_not_called()
    assert not Path(str(p)+'.refresh').exists()


def test_refresh_reply_after_external_credential_replacement_is_ambiguous(protected,monkeypatch):
    p,write=protected;write(near_expiry=True)
    def transport(*args,**kwargs):
        raw=json.loads(p.read_text());raw['tokens']['access_token']='other-rotation';p.write_text(json.dumps(raw))
        return _response({'access_token':'next-token','refresh_token':'next-refresh','token_type':'bearer','expires_in':86400})
    post=Mock(side_effect=transport);monkeypatch.setattr(oauth.requests,'post',post)
    with pytest.raises(OAuthBlocked,match='refresh_outcome_ambiguous'):oauth.load_vk_oauth(refresh_if_expiring=True,authorize=lambda:None)
    assert Path(str(p)+'.refresh').exists() and json.loads(p.read_text())['tokens']['access_token']=='other-rotation'
    post.assert_called_once()


def test_withdrawn_config_and_token_drift_never_publish_read(protected,monkeypatch):
    p,_=protected
    def rotate(*args,**kwargs):
        raw=json.loads(p.read_text());raw['tokens']['access_token']='different';p.write_text(json.dumps(raw))
        return _response({'id':42})
    get=Mock(side_effect=rotate);monkeypatch.setattr(vk.requests,'get',get)
    with pytest.raises(PermissionError):readiness.build_provider_readiness_snapshot(1,'vk_ads')
    get.assert_called_once()
    def config_change(*args,**kwargs):
        monkeypatch.setenv('GROWTH_VK_ADS_ACCOUNT_ID','99');return _response({'id':42})
    get=Mock(side_effect=config_change);monkeypatch.setattr(vk.requests,'get',get)
    with pytest.raises(PermissionError):readiness.build_provider_readiness_snapshot(1,'vk_ads')
    get.assert_called_once()


def test_empty_inventory_skips_stats_and_failed_stats_never_imply_zero(protected,monkeypatch):
    get=Mock(side_effect=[_response(_account()),_response({'count':0,'offset':0,'items':[]})]);monkeypatch.setattr(vk.requests,'get',get)
    result=readiness.build_provider_readiness_snapshot(1,'vk_report')['vk'];assert result['campaigns']==0
    assert result['statistics']['state']=='NO_VERIFIED_ROWS' and get.call_count==2
    get=Mock(side_effect=[_response(_account()),_response({'count':1,'offset':0,'items':[{'id':11}]}),_response({},503)]);monkeypatch.setattr(vk.requests,'get',get)
    result=readiness.build_provider_readiness_snapshot(1,'vk_report')['vk'];assert result['campaigns']==1
    assert result['statistics']['reported_spend_minor'] is None and result['balance']['amount_minor']==150000
