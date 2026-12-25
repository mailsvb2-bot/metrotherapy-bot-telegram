from __future__ import annotations

import copy
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from services import admin_growth_funding_ui as funding_ui
from services import growth_yandex_balance as balance
from services.growth_autopilot import build_provider_depletion_forecast
from services.growth_autopilot_core import direct_depletion_forecast
from services.growth_budget_reservations import current_budget_policy
from services.db import db

ACTOR = 880021


@pytest.fixture
def direct_fixture(monkeypatch, tmp_path):
    path = tmp_path / "forecast-oauth.json"
    path.write_text(json.dumps({"access_token": "fixture-oauth-secret", "token_type": "bearer",
        "scope": "direct:api", "expires_at": (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()}))
    path.chmod(0o600)
    monkeypatch.setenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE",str(path))
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","test-cabinet")
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS","765")
    monkeypatch.setattr("services.growth_apply_gateway.verified_managed_campaign_ids",lambda _:frozenset())
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:uid==ACTOR)
    monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:uid==ACTOR)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator",lambda uid,action:None)
    current=datetime.now(timezone.utc).replace(microsecond=0)
    active={"Id":765,"Currency":"RUB","TimeZone":"Europe/Moscow","State":"ON","Status":"ACCEPTED",
            "Type":"UNIFIED_CAMPAIGN","UnifiedCampaign":{"BiddingStrategy":{
              "Search":{"BiddingStrategyType":"HIGHEST_POSITION","HighestPosition":{"WeeklySpendLimit":500_000_000}},
              "Network":{"BiddingStrategyType":"SERVING_OFF"}},
              "PackageBiddingStrategy":None,"WeeklyBudgetRollover":0}}
    archived={"Id":766,"Currency":"RUB","TimeZone":"Europe/Moscow","State":"ARCHIVED","Status":"ACCEPTED",
              "Type":"UNIFIED_CAMPAIGN"}
    state=SimpleNamespace(clock=current, balance=550, currency="RUB", account_id=42, inventory=[active,archived],
        omission=None, duplicate=False, foreign_day=False, report_code=200, zero=False, mutation=None,
        calls=[], request=None, closes=[])
    monkeypatch.setattr(balance,"_now",lambda:state.clock)
    def post(url,*,json,**kwargs):
        assert not kwargs["allow_redirects"]
        if url.endswith("/live/v4/json/"):
            assert json["method"]=="AccountManagement" and json["param"]=={"Action":"Get","SelectionCriteria":{"Logins":["test-cabinet"]}}
            state.calls.append("balance")
            row={"AccountID":state.account_id,"Login":"test-cabinet","Amount":state.balance,"Currency":state.currency,
                 "Email":"private@example.invalid"}
            body=__import__("json").dumps({"data":{"Accounts":[row]}}).encode()
            close=Mock()
            state.closes.append(close)
            return SimpleNamespace(status_code=200,iter_content=lambda **_:[body[:20],body[20:]],close=close)
        assert kwargs["headers"]["Client-Login"]=="test-cabinet"
        if url.endswith("/campaigns"):
            assert json["method"]=="get" and json["params"]["Page"]=={"Limit":51}
            assert "ARCHIVED" in json["params"]["SelectionCriteria"]["States"]
            state.calls.append("inventory")
            rows=copy.deepcopy(state.inventory)
            return SimpleNamespace(status_code=200,json=lambda:{"result":{"Campaigns":rows}})
        assert url.endswith("/reports")
        state.calls.append("report")
        params=json["params"]
        state.request=params
        assert params["ReportType"]=="CAMPAIGN_PERFORMANCE_REPORT" and params["IncludeVAT"]=="YES"
        assert params["FieldNames"]==["CampaignId","Date","Impressions","Clicks","Cost"]
        criteria=params["SelectionCriteria"]
        assert criteria["Filter"]==[{"Field":"CampaignId","Operator":"IN","Values":["765","766"]}]
        start,end=date.fromisoformat(criteria["DateFrom"]),date.fromisoformat(criteria["DateTo"])
        assert (end-start).days==29 and end==current.astimezone(balance.ZoneInfo("Europe/Moscow")).date()-timedelta(days=1)
        rows=["CampaignId\tDate\tImpressions\tClicks\tCost"]
        for index in range(30):
            day=start+timedelta(days=index)
            for cid in (765,766):
                if state.omission==(cid,index):
                    continue
                cost="0.00" if state.zero else "100.00" if cid==765 else "10.00"
                rows.append(f"{cid}\t{day}\t10\t1\t{cost}")
        if state.duplicate:
            rows.append(rows[-1])
        if state.foreign_day:
            rows.append(f"765\t{end+timedelta(days=1)}\t10\t1\t100.00")
        if state.mutation is not None:
            state.mutation()
        return SimpleNamespace(status_code=state.report_code,content="\n".join(rows).encode())
    monkeypatch.setattr(balance.requests,"post",post)
    return state


def test_owner_forecast_actual_daily_matrix_and_separate_nominal_recommendation(direct_fixture):
    state=direct_fixture
    policy=current_budget_policy()
    passive=funding_ui.read_funding_view(ACTOR)
    assert passive["depletion"] is None and state.calls==[]
    view=funding_ui.read_funding_view(ACTOR,probe_forecast=True)
    evidence=view["depletion"]
    forecast=evidence["forecast"]
    assert state.calls==["balance","inventory","report","inventory"]
    assert evidence["balance"]["amount_minor"]==55000 and evidence["campaigns_total"]==2
    assert [r["spend_minor"] for r in forecast["periods"]]==[11000,77000,330000]
    assert [r["average_daily_minor"] for r in forecast["periods"]]==[11000]*3
    assert forecast["state"]=="SCENARIO" and forecast["weekly_commitments_minor"]==61000
    assert forecast["daily_rate_minor"]==11000 and forecast["depletion_hours"]==120
    assert forecast["recommended_topup_minor"]==22000
    assert evidence["estimated_only"] and not evidence["financial_write_authorized"]
    rendered=funding_ui.format_funding_view(view)
    for wanted in ("5 дн. 0 ч.","Расчётная нехватка на 7 дней: 220 ₽","весь кабинет","не скользящие 24 часа","не счёт"):
        assert wanted in rendered
    assert "private@example.invalid" not in rendered and "test-cabinet" not in rendered
    assert state.closes[0].call_count==1 and current_budget_policy()==policy
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_direct_balance_observation").fetchone()[0]==1
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0]==0
        assert conn.execute("SELECT count(*) FROM growth_apply_requests").fetchone()[0]==0
    passive=funding_ui.read_funding_view(ACTOR)
    assert passive["depletion"] is None and state.calls==["balance","inventory","report","inventory"]
    with pytest.raises(ValueError):
        funding_ui.read_funding_view(ACTOR,probe_direct=True,probe_forecast=True)


@pytest.mark.parametrize("kind,expected,periods",[
    ("older_missing","INSUFFICIENT_EVIDENCE",[11000,77000,None]),
    ("recent_missing","INSUFFICIENT_EVIDENCE",[None,None,None]),
    ("zero","NO_OBSERVED_SPEND",[0,0,0]),
    ("no_active","NO_ACTIVE_COMMITMENTS",[11000,77000,330000]),
    ("unknown_cap","CURRENT_COMMITMENTS_UNKNOWN",[11000,77000,330000]),
])
def test_forecast_missing_rows_never_become_zero_and_unknown_future_withholds_recommendation(direct_fixture,kind,expected,periods):
    state=direct_fixture
    if kind=="older_missing":
        state.omission=(766,0)
    elif kind=="recent_missing":
        state.omission=(766,29)
    elif kind=="zero":
        state.zero=True
    elif kind=="no_active":
        state.inventory[0]["State"]="SUSPENDED"
    else:
        state.inventory[0]["UnifiedCampaign"]["WeeklyBudgetRollover"]=1
    view=funding_ui.read_funding_view(ACTOR,probe_forecast=True)
    forecast=view["depletion"]["forecast"]
    assert forecast["state"]==expected
    assert [row["spend_minor"] for row in forecast["periods"]]==periods
    assert forecast["recommended_topup_minor"] is None and forecast["depletion_hours"] is None
    assert "Прогноз и рекомендуемое пополнение недоступны" in funding_ui.format_funding_view(view)


@pytest.mark.parametrize("kind",["duplicate","foreign_day","pending_report","inventory_drift","nonrub","balance_conflict","stale","midnight"])
def test_forecast_abstains_on_unverified_report_balance_identity_and_stale_observation(direct_fixture,monkeypatch,kind):
    state=direct_fixture
    expected="SPEND_UNAVAILABLE"
    if kind in {"duplicate","foreign_day"}:
        setattr(state,kind,True)
    elif kind=="pending_report":
        state.report_code=202
    elif kind=="inventory_drift":
        state.mutation=lambda:state.inventory[0].update(State="SUSPENDED")
    elif kind=="nonrub":
        state.currency="CHF"
        expected="BALANCE_UNAVAILABLE"
    elif kind=="balance_conflict":
        assert balance.probe_direct_balance(ACTOR)["state"]=="OBSERVED"
        state.account_id=43
        expected="BALANCE_UNAVAILABLE"
    elif kind=="stale":
        state.mutation=lambda:setattr(state,"clock",state.clock+timedelta(seconds=121))
        expected="STALE_EVIDENCE"
    else:
        state.mutation=lambda:setattr(state,"clock",state.clock+timedelta(days=1))
        expected="STALE_EVIDENCE"
    outcome=build_provider_depletion_forecast(staff_id=ACTOR)
    assert outcome["forecast"]["state"]==expected
    assert outcome["forecast"]["periods"]==[] and outcome["forecast"]["recommended_topup_minor"] is None
    assert not outcome["financial_write_authorized"]
    if kind in {"nonrub","balance_conflict"}:
        assert "report" not in state.calls
    if kind in {"stale","midnight"}:
        assert outcome["balance"]["state"]=="HISTORICAL_OBSERVATION"


def test_forecast_reauthorizes_owner_and_configuration_between_provider_reads(direct_fixture,monkeypatch):
    state=direct_fixture
    active=True
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:active and uid==ACTOR)
    def lose_role():
        nonlocal active
        active=False
    state.mutation=lose_role
    with pytest.raises(PermissionError):
        build_provider_depletion_forecast(staff_id=ACTOR)
    assert state.calls==["balance","inventory","report"]
    active=True
    state.calls.clear()
    state.clock+=timedelta(seconds=1)
    state.mutation=lambda:monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","foreign-cabinet")
    with pytest.raises(PermissionError,match="Конфигурация изменилась"):
        build_provider_depletion_forecast(staff_id=ACTOR)
    assert state.calls==["balance","inventory","report"]


def test_forecast_concurrent_balance_readback_identity_change(direct_fixture):
    state=direct_fixture
    def changed():
        with db() as conn:
            conn.execute("UPDATE growth_direct_balance_observation SET identity_conflict=1")
    state.mutation=changed
    outcome=build_provider_depletion_forecast(staff_id=ACTOR)
    assert outcome["forecast"]["state"]=="BALANCE_CHANGED"
    assert outcome["balance"]["state"]=="ACCOUNT_ID_CHANGED" and outcome["forecast"]["depletion_hours"] is None


def test_forecast_pure_integer_rounding_cap_scenario_and_boundaries():
    until=date(2026,12,24)
    daily={until-timedelta(days=i):1 for i in range(30)}
    assert direct_depletion_forecast(balance_minor=50,daily_spend_minor=daily,weekly_commitments_minor=70,until=until)["daily_rate_minor"]==10
    negative=direct_depletion_forecast(balance_minor=-5,daily_spend_minor=daily,weekly_commitments_minor=70,until=until)
    assert negative["depletion_hours"]==0 and negative["recommended_topup_minor"]==75
    large=direct_depletion_forecast(balance_minor=1000,daily_spend_minor=daily,weekly_commitments_minor=7,until=until)
    assert large["recommended_topup_minor"]==0 and large["depletion_hours"]==24000
    assert direct_depletion_forecast(balance_minor=-1,daily_spend_minor=daily,weekly_commitments_minor=2**63-1,until=until)["state"]=="ESTIMATE_OUT_OF_RANGE"
    assert direct_depletion_forecast(balance_minor=0,daily_spend_minor=daily,weekly_commitments_minor=None,until=until)["state"]=="CURRENT_COMMITMENTS_UNKNOWN"


@pytest.mark.parametrize("platform",["vk","max"])
def test_native_forecast_private_verified_binding_and_persisted_reply_no_payments(direct_fixture,platform):
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from runtime.messenger_ingress import _process_and_persist
    from services.messenger.admin_growth_budget import handle_native_budget_command

    state=direct_fixture
    external=ACTOR+100
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    token=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    assert register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token).user_id==ACTOR
    text="/adfunding forecast"
    if platform=="vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external,"text":text}}}
        event_type="message_new"
        group={"object":{"message":{"from_id":external,"peer_id":2000000001,"text":text}}}
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":text}}}
        event_type="message_created"
        group={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"chat"},"body":{"text":text}}}
    extracted={"user_id":external,"external_user_id":str(external),"username":None,"display_name":None,"first_name":None,"text":text}
    assert handle_native_budget_command(platform=platform,payload=group,extracted=extracted,text=text) is None
    assert state.calls==[]
    key="forecast-"+platform
    assert _process_and_persist(platform=platform,event_key=key,payload=payload,extracted=extracted,normalized_text=text,event_type=event_type)==(True,ACTOR,1)
    with db() as conn:
        row=conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,key)).fetchone()
        rendered=json.loads(row[0])[0]["text"]
        assert "Расчётная нехватка на 7 дней: 220 ₽" in rendered
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0]==0
    assert len(state.calls)==4
    assert _process_and_persist(platform=platform,event_key=key,payload=payload,extracted=extracted,normalized_text=text,event_type=event_type)==(False,0,0)
    assert len(state.calls)==4


@pytest.mark.asyncio
async def test_telegram_forecast_button_is_private_explicit_and_never_opens_payment(direct_fixture,monkeypatch):
    from handlers.admin_reports import growth_autopilot as ui
    state=direct_fixture
    edit,answer=AsyncMock(),AsyncMock()
    monkeypatch.setattr(ui,"safe_edit_report",edit)
    monkeypatch.setattr(ui,"safe_answer_callback",answer)
    ctx=SimpleNamespace(uid=ACTOR)
    prefix="admin:growth:autopilot:funding"
    def cb(data,private=True):
        return SimpleNamespace(data=data,message=SimpleNamespace(chat=SimpleNamespace(type="private" if private else "group")))
    assert await ui.run(cb(prefix),None,ctx,None)
    assert state.calls==[]
    buttons=[b for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row]
    assert any(b.callback_data==prefix+":forecast" for b in buttons)
    assert await ui.run(cb(prefix+":forecast",False),None,ctx,None)
    assert state.calls==[] and answer.await_count==1
    assert await ui.run(cb(prefix+":forecast"),None,ctx,None)
    assert len(state.calls)==4 and "Расчётная нехватка на 7 дней: 220 ₽" in edit.await_args.args[1]
    assert all(len(b.callback_data.encode())<=64 for row in edit.await_args.kwargs["reply_markup"].inline_keyboard for b in row if b.callback_data)
