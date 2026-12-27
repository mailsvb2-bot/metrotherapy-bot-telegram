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
    passive=funding.read_funding_view(1);get.assert_not_called();assert passive['providers'][1]['balance']['state']=='ACCOUNT_UNVERIFIED'
    result=funding.read_funding_view(1,probe_vk=True);assert result['providers'][1]['balance']['amount_minor']==150000
    assert not result['providers'][1]['verified'] and not result['autotopup_enabled']
    rendered=funding.format_funding_view(result);assert '1500.00 RUB' in rendered and 'Не подтверждение суммы для расходования' in rendered
    assert funding.read_funding_view(1)['providers'][1]['balance']['state']=='HISTORICAL_OBSERVATION'
    assert result['providers'][1]['identity']['state']=='RECENT_ACCOUNT_IDENTITY'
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

@pytest.mark.parametrize("route", ["telegram", "vk", "max"])
def test_vk_balance_identity_local_plan_handoff_without_spend(protected, monkeypatch, route):
    from services import growth_funding_requests as funding
    from services import growth_vk_balance as balance
    from services.admin_growth_funding_intent import execute_intent
    from services.admin_growth_funding_ui import format_funding_view, read_funding_view
    from services.db import db
    from services.growth_budget_reservations import current_budget_policy
    from services.growth_funding_account import read_funding_account, read_funding_account_identity

    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)
    get = Mock(side_effect=[_response(_account()), _response({"count": 1, "offset": 0, "items": [{"id": 11}]})])
    monkeypatch.setattr(vk.requests, "get", get)
    post = Mock(side_effect=AssertionError("no monetary or refresh request"))
    monkeypatch.setattr(oauth.requests, "post", post)
    budget = current_budget_policy()
    args = dict(actor_id=1, provider="vk_ads", account_id="42", amount_minor=50000, currency="RUB", idempotency_key="vk-fixture-" + route)
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**args)
    assert balance.probe_vk_funding_balance(1)["state"] == "OBSERVED"
    identity = read_funding_account_identity(1, "vk_ads", "42")
    assert identity["state"] == "RECENT_ACCOUNT_IDENTITY" and identity["account_currency"] == "RUB"
    assert not read_funding_account("vk_ads", "42").verified
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_request(**args)
    for wrong in ({"account_id": "43"}, {"currency": "USD"}):
        with pytest.raises(funding.FundingRequestBlocked):
            funding.prepare_funding_plan(**{**args, **wrong})
    view = read_funding_view(1)
    assert view["providers"][1]["balance"]["state"] == "HISTORICAL_OBSERVATION"
    assert "/adfunding plan vk" in format_funding_view(view)
    text = execute_intent(1, route, "/adfunding plan vk 500 RUB", "source-1")
    assert "planning_local_only" in text and "не подтвердила допустимость" in text
    command = next(line.split(": ",1)[1] for line in text.splitlines() if "/adfunding plan-confirm" in line)
    _,_,request_id,token = command.split()
    with pytest.raises(PermissionError):
        funding.confirm_funding_plan(actor_id=2, request_id=request_id, confirmation_token=token)
    handoff = execute_intent(1, route, command, "source-2")
    assert "planning_handoff_local_only" in handoff and "не платёжная ссылка" in handoff and "https://ads.vk.com/" in handoff
    assert "https://ads.vk.com/" not in execute_intent(1,route,command,"source-3")
    with pytest.raises(funding.FundingRequestBlocked):
        funding.verify_funding_request(actor_id=1, request_id=request_id)
    row = funding.read_funding_request(actor_id=1,request_id=request_id)
    assert row["credited_at"] is None and row["manual_provider_url"] is None
    assert current_budget_policy() == budget
    with db() as conn:
        raw = conn.execute("SELECT value FROM engine_state WHERE key=?", (balance._key("42"),)).fetchone()["value"]
        assert "fixture-token" not in raw and "fixture-secret" not in raw and "fixture-refresh" not in raw
        payment = conn.execute("SELECT external_transaction_digest,evidence_digest,credited_at FROM growth_funding_requests WHERE request_id=?", (request_id,)).fetchone()
        assert all(payment[k] is None for k in ("external_transaction_digest","evidence_digest","credited_at"))
    assert get.call_count == 2
    post.assert_not_called()


def test_vk_plan_blocks_expired_observation_credential_and_account_change(protected, monkeypatch):
    from datetime import timedelta
    from services import growth_funding_requests as funding
    from services import growth_vk_balance as balance
    from services.db import db, tx

    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)
    get = Mock(side_effect=[_response(_account()), _response({"count": 0, "offset": 0, "items": []})])
    monkeypatch.setattr(vk.requests, "get", get)
    assert balance.probe_vk_funding_balance(1)["state"] == "OBSERVED"
    args = dict(actor_id=1, provider="vk_ads", account_id="42", amount_minor=50000, currency="RUB", idempotency_key="vk-fixture-stale")
    plan = funding.prepare_funding_plan(**args)
    now = funding._now()
    monkeypatch.setattr(funding, "_now", lambda: now+timedelta(minutes=16))
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args,"idempotency_key":"vk-fixture-expired"})
    monkeypatch.setattr(funding,"_now",lambda:now)
    p,_ = protected
    data = json.loads(p.read_text());data["tokens"]["access_token"]="rotated-fixture-token";p.write_text(json.dumps(data))
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_plan(actor_id=1,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
    assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_UNVERIFIED"
    funding.cancel_funding_request(actor_id=1,request_id=plan["request_id"])
    changed = _account(); changed["account"]["id"]=99
    monkeypatch.setattr(vk.requests,"get",Mock(side_effect=[_response(changed),_response({"count":0,"offset":0,"items":[]})]))
    assert balance.probe_vk_funding_balance(1)["state"]=="ACCOUNT_ID_CHANGED"
    assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_ID_CHANGED"
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args,"idempotency_key":"vk-fixture-conflict"})
    with db() as conn, tx(conn):
        conn.execute("UPDATE engine_state SET value=? WHERE key=?",("malformed",balance._key("42")))
    assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_ID_CHANGED"

def test_vk_concurrent_plan_confirmation_is_one_cabinet_handoff(protected, monkeypatch):
    from services import growth_funding_requests as funding
    from services import growth_vk_balance as balance

    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)
    monkeypatch.setattr(vk.requests, "get", Mock(side_effect=[_response(_account()), _response({"count": 0, "offset": 0, "items": []})]))
    assert balance.probe_vk_funding_balance(1)["state"] == "OBSERVED"
    plan = funding.prepare_funding_plan(actor_id=1,provider="vk_ads",account_id="42",amount_minor=50_000,currency="RUB",idempotency_key="vk-confirm-race")
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(lambda _: funding.confirm_funding_plan(actor_id=1,request_id=plan["request_id"],
                            confirmation_token=plan["confirmation_token"]),range(2)))
    assert sum(row["official_cabinet_url"] == "https://ads.vk.com/" for row in result) == 1
    assert all(row["credited_at"] is None and row["manual_provider_url"] is None for row in result)


@pytest.mark.parametrize("value", ['{"conflict":false,"conflict":true}', "[]", "x"*4097])
def test_corrupt_vk_snapshot_fails_closed(protected, monkeypatch, value):
    from services import growth_vk_balance as balance
    from services.db import db,tx

    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)
    with db() as conn, tx(conn):
        conn.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)",(balance._key("42"),value,0))
    assert balance.read_vk_balance_snapshot(1)["state"] == "ACCOUNT_ID_CHANGED"
    assert balance.read_vk_account_identity(1,"42")["identity_digest"] is None


def _funding_owner(monkeypatch):
    monkeypatch.setattr("services.admin.is_platform_admin", lambda uid: uid == 1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda uid, action: None)


def test_vk_balance_local_boundaries_and_monotonic_observations(protected, monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services import growth_vk_balance as balance

    _funding_owner(monkeypatch)
    credential = oauth.load_vk_oauth()
    observed = vk._nominal_balance(_account())
    assert observed is not None
    with pytest.raises(PermissionError):
        balance.record_vk_balance(1, "43", 73, observed, credential)
    for provider_id, changes in (
        (True, {}),
        (73, {"observed_at": None}),
        (73, {"observed_at": (datetime.now(timezone.utc)-timedelta(minutes=3)).isoformat()}),
        (73, {"amount_minor": True}),
        (73, {"held_minor": -1}),
    ):
        assert balance.record_vk_balance(1, "42", provider_id, {**observed, **changes}, credential)["state"] == "ACCOUNT_UNVERIFIED"
    assert balance.read_vk_balance_snapshot(1)["state"] == "ACCOUNT_UNVERIFIED"
    first = balance.record_vk_balance(1, "42", 73, observed, credential)
    assert first["state"] == "OBSERVED"
    older = dict(observed, observed_at=(datetime.fromisoformat(observed["observed_at"])-timedelta(seconds=1)).isoformat(),
                 amount_minor=first["amount_minor"]+500)
    historical = balance.record_vk_balance(1, "42", 73, older, credential)
    assert historical["state"] == "HISTORICAL_OBSERVATION" and historical["amount_minor"] == first["amount_minor"]
    assert balance.read_vk_account_identity(1, "42", now=datetime.now())["state"] == "ACCOUNT_UNVERIFIED"
    monkeypatch.setattr(balance, "_now", lambda: datetime.fromisoformat(observed["observed_at"])-timedelta(seconds=1))
    assert balance.read_vk_balance_snapshot(1)["state"] == "ACCOUNT_UNVERIFIED"


@pytest.mark.parametrize("during", ["lock", "store", "read"])
def test_rotated_vk_credential_never_authorizes_inflight_observation(protected, monkeypatch, during):
    from services import growth_vk_balance as balance

    _funding_owner(monkeypatch)
    p,_ = protected
    credential = oauth.load_vk_oauth()
    observation = vk._nominal_balance(_account())
    assert observation is not None
    def rotate():
        data = json.loads(p.read_text())
        data["tokens"]["access_token"] = "rotated-fixture-boundary"
        p.write_text(json.dumps(data))
    if during == "read":
        assert balance.record_vk_balance(1,"42",73,observation,credential)["state"]=="OBSERVED"
        original=balance._read
        def read(*args):
            row=original(*args)
            rotate()
            return row
        monkeypatch.setattr(balance,"_read",read)
        assert balance.read_vk_account_identity(1,"42")["state"]=="ACCOUNT_UNVERIFIED"
    else:
        original = balance.observation_lock if during == "lock" else balance._store
        def change(*args):
            original(*args)
            rotate()
        monkeypatch.setattr(balance,"observation_lock" if during=="lock" else "_store",change)
        with pytest.raises(PermissionError):
            balance.record_vk_balance(1,"42",73,observation,credential)
        assert balance.read_vk_account_identity(1,"42")["state"]=="ACCOUNT_UNVERIFIED"


def test_vk_protected_file_and_database_failure_are_not_authority(protected, monkeypatch):
    import sqlite3
    from services import growth_vk_balance as balance
    _funding_owner(monkeypatch)
    p,write = protected
    saved=p.read_bytes()
    p.unlink()
    assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_UNVERIFIED"
    p.write_bytes(saved);p.chmod(0o600)
    raw=json.loads(saved)
    raw["obtained_at"]-=90000
    p.write_text(json.dumps(raw))
    assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_UNVERIFIED"
    write()
    with monkeypatch.context() as mp:
        mp.setattr(balance,"_read",Mock(side_effect=sqlite3.OperationalError("synthetic")))
        assert balance.read_vk_balance_snapshot(1)["state"]=="ACCOUNT_UNVERIFIED"
    with monkeypatch.context() as mp:
        mp.setattr(balance,"record_vk_balance",Mock(side_effect=sqlite3.OperationalError("synthetic")))
        mp.setattr(vk.requests,"get",Mock(side_effect=[_response(_account()),_response({"count":0,"offset":0,"items":[]})]))
        assert balance.probe_vk_funding_balance(1)["state"]=="OBSERVATION_UNAVAILABLE"
    with monkeypatch.context() as mp:
        mp.setattr(balance,"record_vk_balance",Mock(side_effect=PermissionError("revoked")))
        mp.setattr(vk.requests,"get",Mock(return_value=_response(_account())))
        with pytest.raises(PermissionError):
            balance.probe_vk_funding_balance(1)
        vk.requests.get.assert_called_once()


def test_vk_statistics_invalid_counts_negative_and_overflow_never_imply_zero():
    args = {"ids": frozenset({11}), "account_id": 42, "since": "2026-12-19", "until": "2026-12-25", "currency": "RUB"}
    base = {"shows": 12, "clicks": 2, "spent": "4.50"}
    for invalid in (
        {"shows": 2, "clicks": 3, "spent": "4.50"},
        {**base, "spent": "-1.00"},
        {**base, "spent": "unknown"},
    ):
        body = {"count": 1, "offset": 0, "items": [{"id": 11, "user_id": 42, "total": {"base": invalid}}],
                "total": {"base": invalid}}
        result = vk._report_summary(body, **args)
        assert result["reported_spend_minor"] is None and not result["spend_verified"]
    huge = {**base, "spent": "99999999999999999"}
    body = {"count": 1, "offset": 0, "items": [{"id": 11, "user_id": 42, "total": {"base": huge}}],
            "total": {"base": huge}}
    assert vk._report_summary(body, **args)["reported_spend_minor"] is None


def test_vk_local_plan_exact_retry_rotation_and_cross_request_rejection(protected, monkeypatch):
    from services import growth_funding_requests as funding
    from services import growth_vk_balance as balance
    from services.growth_funding_account import lock_funding_account_observation
    from services.db import db, tx

    _funding_owner(monkeypatch)
    get = Mock(side_effect=[_response(_account()), _response({"count": 0, "offset": 0, "items": []})])
    monkeypatch.setattr(vk.requests, "get", get)
    post = Mock(side_effect=AssertionError("no monetary calls"))
    monkeypatch.setattr(oauth.requests, "post", post)
    assert balance.probe_vk_funding_balance(1)["state"] == "OBSERVED"
    args = dict(actor_id=1, provider="vk_ads", account_id="42", amount_minor=50_000, currency="RUB", idempotency_key="vk-fixture-repeat")
    first = funding.prepare_funding_plan(**args)
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args, "amount_minor": 60_000})
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args, "idempotency_key": "vk-fixture-second"})
    second = funding.prepare_funding_plan(**args)
    assert first["request_id"] == second["request_id"] and first["confirmation_token"] != second["confirmation_token"]
    def confirm(token):
        return funding.confirm_funding_plan(actor_id=1, request_id=first["request_id"], confirmation_token=token)
    for invalid in ("short", first["confirmation_token"]):
        with pytest.raises(funding.FundingRequestBlocked):
            confirm(invalid)
    result = confirm(second["confirmation_token"])
    assert result["confirmed_at"] and result["credited_at"] is None
    repeated = funding.prepare_funding_plan(**args)
    assert repeated["request_id"] == result["request_id"] and repeated.get("confirmation_token") is None
    with db() as conn, tx(conn), pytest.raises(ValueError, match="Unsupported advertising provider"):
        lock_funding_account_observation(conn, "unsupported", funding._now())
    assert get.call_count == 2
    post.assert_not_called()


def _base_report(ids=(11,), spent="7.00", *, user_id=42):
    from decimal import Decimal
    base = {"shows": 100, "clicks": 5, "spent": spent}
    total = {"shows": 100*len(ids), "clicks": 5*len(ids),
             "spent": str(Decimal(spent)*len(ids))}
    return {"count":len(ids), "offset":0, "items":[{"id":i,"user_id":user_id,"total":{"base":base}} for i in ids],
            "total":{"base":total}}


def _get_report(monkeypatch, *, ids=(11,), spent="7.00", user=None):
    calls=Mock(side_effect=[_response(user or _account()), _response({"count":len(ids),"offset":0,"items":[{"id":i} for i in ids]}),
                            _response(_base_report(ids,spent))])
    monkeypatch.setattr(vk.requests,"get",calls)
    return calls


def _report_clock(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from services import growth_vk_balance as balance
    now=[(datetime.now(timezone.utc)-timedelta(days=1)).replace(hour=12,minute=0,second=0,microsecond=0)]
    class ReportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0].astimezone(tz) if tz is not None else now[0].replace(tzinfo=None)
    monkeypatch.setattr(vk,"datetime",ReportClock)
    monkeypatch.setattr(balance,"_now",lambda:now[0])
    return now


def test_vk_report_local_history_reopen_deduplicate_revision_and_scope(protected,monkeypatch):
    from datetime import timedelta
    from services import growth_vk_balance as balance
    from services.db import db
    from services.growth_budget_reservations import current_budget_policy
    from services.growth_funding_requests import list_funding_requests

    _funding_owner(monkeypatch)
    policy=current_budget_policy()
    post=Mock(side_effect=AssertionError("no monetary or refresh calls"))
    monkeypatch.setattr(oauth.requests,"post",post)
    now=_report_clock(monkeypatch)
    calls=_get_report(monkeypatch)
    first=readiness.build_provider_readiness_snapshot(1,"vk_report")
    assert first["vk"]["report_observation"]=="OBSERVATION_SAVED"
    assert first["vk"]["statistics"]["spend_verified"] is False
    assert "Снимок сохранён локально" in readiness.format_provider_readiness(first)
    assert calls.call_count==3
    no_get=Mock(side_effect=AssertionError("history must not call provider"))
    monkeypatch.setattr(vk.requests,"get",no_get)
    local=readiness.build_provider_readiness_snapshot(1,"vk_history")
    assert local["vk"]["balance"] is None and not local["vk"]["account_identity_verified"]
    assert local["vk_report_history"]["source"]=="vk_ads_base_campaign_day"
    assert local["vk_report_history"]["state"]=="HISTORICAL_OBSERVATIONS"
    assert len(local["vk_report_history"]["rows"])==1
    assert local["vk_report_history"]["rows"][0]["reported_average_daily_minor"]==100
    assert not local["writes_authorized"]
    no_get.assert_not_called()
    # Same exact totals update the observation timestamp without growing history.
    now[0]+=timedelta(milliseconds=5)
    _get_report(monkeypatch)
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    assert len(balance.read_vk_report_observations(1)["rows"])==1
    # Provider revises the same report. Different campaign inventory cannot be
    # treated as a correction to the same report even with equal dates.
    now[0]+=timedelta(milliseconds=5)
    _get_report(monkeypatch,spent="0.00")
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    rows=balance.read_vk_report_observations(1)["rows"]
    assert rows[0]["reported_spend_minor"]==0 and rows[0]["same_scope_revision"] is True
    now[0]+=timedelta(milliseconds=5)
    _get_report(monkeypatch,ids=(12,),spent="14.00")
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    rows=balance.read_vk_report_observations(1)["rows"]
    assert rows[0]["same_scope_revision"] is False and rows[1]["same_scope_revision"] is True
    # Storage is bounded, no provider account/campaign identifiers or tokens in
    # normalized evidence or UI. Explicit accepted zero is distinct from failure.
    for cost in ("21.00","28.00","35.00"):
        now[0]+=timedelta(milliseconds=5)
        _get_report(monkeypatch,ids=(12,),spent=cost)
        readiness.build_provider_readiness_snapshot(1,"vk_report")
    assert len(balance.read_vk_report_observations(1)["rows"])==4
    with db() as conn:
        raw=conn.execute("SELECT value FROM engine_state WHERE key=?",(balance._report_key("42"),)).fetchone()["value"]
        data=json.loads(raw)
        assert data["source"]=="vk_ads_base_campaign_day" and len(data["rows"])==4
        assert "fixture-token" not in raw and "fixture-secret" not in raw
        assert all("campaign_id" not in item and "ids" not in item for item in data["rows"])
    assert current_budget_policy()==policy and list_funding_requests(actor_id=1)==[]
    post.assert_not_called()


def test_vk_history_scope_revocation_reopen_and_mismatched_financial_identity(protected,monkeypatch):
    import os
    import subprocess
    import sys
    from datetime import timedelta
    from services import growth_vk_balance as balance
    from services.db import core
    now=_report_clock(monkeypatch)
    p,_=protected
    _get_report(monkeypatch)
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    no_get=Mock(side_effect=AssertionError("no history provider read"))
    monkeypatch.setattr(vk.requests,"get",no_get)
    # A new process with the same actual SQLite database and protected account
    # reopens the report, not any process-local cache.
    script="""from unittest.mock import patch
import json
from services.growth_vk_balance import read_vk_report_observations
with patch('services.growth_provider_readiness._require_provider_report',return_value=True), patch('requests.get',side_effect=AssertionError('no external GET')), patch('requests.post',side_effect=AssertionError('no external POST')):
    print(json.dumps(read_vk_report_observations(1)))
"""
    fresh=subprocess.run([sys.executable,"-c",script],env={**os.environ,"METRO_DB_PATH":str(core.DB_PATH)},
                        text=True,capture_output=True,check=True,timeout=20)
    reopened=json.loads(fresh.stdout.splitlines()[-1])
    assert reopened["state"]=="HISTORICAL_OBSERVATIONS" and reopened["rows"][0]["reported_spend_minor"]==700
    with pytest.raises(PermissionError):
        readiness.build_provider_readiness_snapshot(2,"vk_history")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID","99")
    assert balance.read_vk_report_observations(1)["rows"]==[]
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID","42")
    raw=json.loads(p.read_text());raw["tokens"]["access_token"]="rotated-fixture-token";p.write_text(json.dumps(raw))
    assert balance.read_vk_report_observations(1)["rows"]==[]
    no_get.assert_not_called()
    now[0]+=timedelta(milliseconds=5)
    _get_report(monkeypatch,spent="8.00")
    assert readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]["report_observation"]=="OBSERVATION_SAVED"
    assert len(balance.read_vk_report_observations(1)["rows"])==1
    now[0]+=timedelta(milliseconds=5)
    foreign=_account();foreign["account"]["id"]=74
    _get_report(monkeypatch,user=foreign)
    conflict=readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]
    assert conflict["report_observation"]=="ACCOUNT_ID_CHANGED" and conflict["balance"] is None
    assert conflict["statistics"]["reported_spend_minor"] is None and not conflict["account_identity_verified"]
    assert balance.read_vk_report_observations(1)["state"]=="ACCOUNT_ID_CHANGED"
    _get_report(monkeypatch)
    assert readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]["report_observation"]=="ACCOUNT_ID_CHANGED"


def test_vk_report_failed_observation_and_corrupt_history_fail_closed(protected,monkeypatch):
    from services import growth_vk_balance as balance
    from services.db import db,tx
    _get_report(monkeypatch)
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    original=balance.read_vk_report_observations(1)
    # Missing rows/transport failures do not replace the previous observation
    # with zero, and no new observation is recorded.
    calls=Mock(side_effect=[_response(_account()),_response({"count":1,"offset":0,"items":[{"id":11}]}),_response({},503)])
    monkeypatch.setattr(vk.requests,"get",calls)
    result=readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]
    assert result["statistics"]["reported_spend_minor"] is None and result["report_observation"] is None
    assert balance.read_vk_report_observations(1)==original
    with db() as conn,tx(conn):
        conn.execute("UPDATE engine_state SET value=? WHERE key=?",('{"rows":[]}',balance._report_key("42")))
    assert balance.read_vk_report_observations(1)["state"]=="ACCOUNT_ID_CHANGED"


def test_vk_report_projection_rejects_malformed_authority_and_older_observations(protected,monkeypatch):
    from datetime import timedelta
    from services import growth_vk_balance as balance
    now=_report_clock(monkeypatch)
    _get_report(monkeypatch)
    current=readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]["statistics"]
    cred=oauth.load_vk_oauth()
    before=balance.read_vk_report_observations(1)
    for provider_id,ids,report in (
        (True,frozenset({11}),current),(73,frozenset(),current),(73,frozenset({True}),current),
        (73,frozenset({11}),{**current,"spend_verified":True}),
        (73,frozenset({11}),{**current,"vat_included":True}),
        (73,frozenset({11}),{**current,"fees_included":False}),
        (73,frozenset({11}),{**current,"currency":"USD"}),
        (73,frozenset({11}),{**current,"state":"NO_VERIFIED_ROWS"}),
        (73,frozenset({11}),{**current,"since":"invalid"}),
        (73,frozenset({11}),{**current,"until":current["since"]}),
        (73,frozenset({11}),{**current,"clicks":current["impressions"]+1}),
        (73,frozenset({11}),{**current,"reported_spend_minor":True}),
        (73,frozenset({11}),{**current,"reported_spend_minor":-1}),
    ):
        assert balance.record_vk_report_observation(1,"42",provider_id,ids,report,cred)=="OBSERVATION_UNAVAILABLE"
        assert balance.read_vk_report_observations(1)==before
    assert balance.record_vk_report_observation(1,"42",73,frozenset({11}),current,cred)=="OBSERVATION_NOT_NEWER"
    now[0]-=timedelta(milliseconds=5)
    assert balance.record_vk_report_observation(1,"42",73,frozenset({11}),current,cred)=="OBSERVATION_NOT_NEWER"
    assert balance.read_vk_report_observations(1)["rows"]==[]  # future-dated evidence cannot be displayed
    now[0]+=timedelta(milliseconds=10)
    assert balance.read_vk_report_observations(1)==before
    now[0]+=timedelta(days=1)
    assert balance.record_vk_report_observation(1,"42",73,frozenset({11}),current,cred)=="OBSERVATION_UNAVAILABLE"


def test_vk_report_history_rechecks_owner_after_read_and_financial_conflict(protected,monkeypatch):
    from services import growth_vk_balance as balance
    from services.db import db,tx
    _funding_owner(monkeypatch)
    _get_report(monkeypatch)
    readiness.build_provider_readiness_snapshot(1,"vk_report")
    saved=balance.read_vk_report_observations(1)
    read=balance._report_read
    allowed=[True]
    monkeypatch.setattr(readiness,"_require_provider_report",lambda uid:uid==1 and allowed[0])
    def revoke(*args):
        row=read(*args);allowed[0]=False;return row
    monkeypatch.setattr(balance,"_report_read",revoke)
    with pytest.raises(PermissionError):
        balance.read_vk_report_observations(1)
    allowed[0]=True
    monkeypatch.setattr(balance,"_report_read",read)
    assert balance.read_vk_report_observations(1)==saved
    get=Mock(side_effect=[_response(_account()),_response({"count":0,"offset":0,"items":[]})])
    monkeypatch.setattr(vk.requests,"get",get)
    assert balance.probe_vk_funding_balance(1)["state"]=="OBSERVED"
    # The existing balance observation owner records the sticky account conflict.
    foreign=_account();foreign["account"]["id"]=74
    monkeypatch.setattr(vk.requests,"get",Mock(side_effect=[_response(foreign),_response({"count":0,"offset":0,"items":[]})]))
    assert balance.probe_vk_funding_balance(1)["state"]=="ACCOUNT_ID_CHANGED"
    assert balance.read_vk_report_observations(1)["state"]=="ACCOUNT_ID_CHANGED"
    with db() as conn,tx(conn):
        # Synthetic corruption cannot silently regenerate old history.
        conn.execute("UPDATE engine_state SET value=? WHERE key=?",('{"rows":[]}',balance._report_key("42")))
    _get_report(monkeypatch)
    assert readiness.build_provider_readiness_snapshot(1,"vk_report")["vk"]["report_observation"]=="ACCOUNT_ID_CHANGED"
