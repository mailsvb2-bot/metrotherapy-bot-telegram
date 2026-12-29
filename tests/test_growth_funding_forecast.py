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


def test_local_warning_policy_episode_dedup_recovery_and_stale(direct_fixture):
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy
    from services.admin_growth_funding_intent import execute_intent
    state = direct_fixture
    original = current_budget_policy()
    assert read_warning_policy(ACTOR)["mode"] == "manual"
    assert not read_warning_policy(ACTOR)["available"]
    balance.probe_direct_balance(ACTOR)
    cfg = read_warning_policy(ACTOR)
    assert cfg["available"] and cfg["version"] == 0 and not cfg["autotopup_enabled"]
    text = execute_intent(ACTOR, "telegram", f"/adfunding policy recommend 600 0 {cfg['account_tag']}", "1")
    assert "рекомендательный" in text
    cfg = read_warning_policy(ACTOR)
    assert cfg["version"] == 1 and cfg["threshold_minor"] == 60000
    with pytest.raises(ValueError):
        change_warning_policy(ACTOR, mode="manual", threshold_minor=None, expected_version=0, account_tag=cfg["account_tag"])
    with pytest.raises(ValueError):
        change_warning_policy(ACTOR, mode="manual", threshold_minor=None, expected_version=1, account_tag="a"*24)
    with pytest.raises(PermissionError):
        change_warning_policy(ACTOR+1, mode="manual", threshold_minor=None, expected_version=1, account_tag=cfg["account_tag"])

    def probe():
        state.clock += timedelta(seconds=1)
        return funding_ui.read_funding_view(ACTOR, probe_forecast=True)
    view = probe()
    assert view["depletion"]["warning"] == "RECORDED"
    assert "Уведомление не отправлено" in funding_ui.format_funding_view(view)
    view = probe()
    assert view["depletion"]["warning"] == "ALREADY_RECORDED"
    # Unknown forecast cannot clear a warning even with a seemingly ample balance.
    state.balance = 2000
    state.omission = (766,0)
    assert probe()["depletion"]["warning"] == "UNVERIFIED"
    assert read_warning_policy(ACTOR)["warning"] is not None
    state.omission = None
    assert probe()["depletion"]["warning"] == "NOT_TRIGGERED"
    assert read_warning_policy(ACTOR)["warning"] is None
    state.balance = 550
    assert probe()["depletion"]["warning"] == "RECORDED"
    result = change_warning_policy(ACTOR, mode="manual", threshold_minor=None, expected_version=1, account_tag=cfg["account_tag"])
    assert result["version"] == 2 and result["warning"] is None
    assert probe()["depletion"]["warning"] == "MANUAL"
    with db() as conn:
        rows = conn.execute("SELECT close_reason FROM growth_funding_warning_evidence ORDER BY as_of").fetchall()
        assert [r["close_reason"] for r in rows] == ["RECOVERED", "POLICY_CHANGED"]
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM growth_apply_requests").fetchone()[0] == 0
    assert current_budget_policy() == original


def test_concurrent_exact_observation_one_warning_and_identity_change(direct_fixture):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy, record_verified_forecast
    state = direct_fixture
    balance.probe_direct_balance(ACTOR)
    cfg = read_warning_policy(ACTOR)
    change_warning_policy(ACTOR, mode="recommend", threshold_minor=60000, expected_version=0, account_tag=cfg["account_tag"])
    state.clock += timedelta(seconds=1)
    evidence = balance.probe_direct_funding_evidence(ACTOR)
    forecast = direct_depletion_forecast(balance_minor=evidence["balance"]["amount_minor"],
        daily_spend_minor=evidence["daily_spend_minor"], weekly_commitments_minor=evidence["weekly_commitments_minor"], until=evidence["until"])
    gate = Barrier(2)
    def submit(_):
        gate.wait(timeout=10)
        return record_verified_forecast(ACTOR, evidence=evidence, forecast=forecast)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit, (1, 2))) == ["ALREADY_RECORDED", "RECORDED"]
    assert record_verified_forecast(ACTOR, evidence=evidence, forecast={**forecast, "daily_rate_minor": 1}) == "UNVERIFIED"
    for malformed in (None, {}, {**evidence, "daily_spend_minor": []},
                      {**evidence, "daily_spend_minor": {**evidence["daily_spend_minor"], evidence["until"]+timedelta(days=1): 0}},
                      {**evidence, "until": evidence["until"]-timedelta(days=1)},
                      {**evidence, "weekly_commitments_minor": True}):
        assert record_verified_forecast(ACTOR, evidence=malformed, forecast=forecast) == "UNVERIFIED"

    state.account_id = 43
    state.clock += timedelta(seconds=1)
    assert balance.probe_direct_balance(ACTOR)["state"] == "ACCOUNT_ID_CHANGED"
    assert record_verified_forecast(ACTOR, evidence=evidence, forecast=forecast) == "UNVERIFIED"
    assert not read_warning_policy(ACTOR)["available"]
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_funding_warning_evidence").fetchone()[0] == 1
        assert conn.execute("SELECT closed_at FROM growth_funding_warning_evidence").fetchone()[0] is None
    rendered = funding_ui.format_funding_view(funding_ui.read_funding_view(ACTOR))
    for forbidden in ("test-cabinet", "fixture-oauth-secret", "private@example.invalid"):
        assert forbidden not in rendered


@pytest.mark.parametrize("platform", ["vk", "max"])
def test_notification_consent_exact_private_owner_binding_no_dispatch(direct_fixture, platform):
    from services.growth_funding_notification_preference import read_notification_preference
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from services.messenger.admin_growth_budget import handle_native_budget_command
    from services.admin_growth_funding_intent import execute_intent

    state = direct_fixture
    external = ACTOR + 100
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    token = issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
    register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token)
    balance.probe_direct_balance(ACTOR)
    cfg = read_warning_policy(ACTOR)
    change_warning_policy(ACTOR, mode="recommend", threshold_minor=60000, expected_version=cfg["version"], account_tag=cfg["account_tag"])
    pref = read_notification_preference(ACTOR)
    assert pref["available"] and pref["state"] == "OFF" and not pref["opt_in"]
    text = f"/adfunding notify on 0 {pref['account_tag']}"
    if platform == "vk":
        payload={"object":{"message":{"id":7,"from_id":external,"peer_id":external,"text":text}}}
        group={"object":{"message":{"id":8,"from_id":external,"peer_id":2000000001,"text":text}}}
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"mid":"mid.7","text":text}}}
        group={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"chat"},"body":{"mid":"mid.8","text":text}}}
    extracted={"external_user_id":str(external),"text":text}
    assert handle_native_budget_command(platform=platform,payload=group,extracted=extracted,text=text) is None
    assert not read_notification_preference(ACTOR)["opt_in"]
    assert handle_native_budget_command(platform=platform,payload=payload,extracted=extracted,text=text)[0] == ACTOR
    pref = read_notification_preference(ACTOR)
    assert pref["opt_in"] and pref["recipient_verified"] and pref["platform"] == platform
    assert pref["version"] == 1 and not pref["delivery_supported"] and not pref["delivery_queued"] and not pref["delivered"]
    # Replay old version doesn't create another consent. Unproven recipient string cannot replace it.
    handle_native_budget_command(platform=platform,payload=payload,extracted=extracted,text=text)
    assert read_notification_preference(ACTOR)["version"] == 1
    assert "Нет права" in execute_intent(ACTOR,platform,f"/adfunding notify on 1 {pref['account_tag']}","other",private_recipient=str(external+1))
    state.clock += timedelta(seconds=1)
    view = funding_ui.read_funding_view(ACTOR,probe_forecast=True)
    assert view["depletion"]["warning"] == "RECORDED"
    assert view["warning_policy"]["warning"]["notification_state"] == "TRANSPORT_UNPROVEN"
    assert "в очередь доставки не добавлено" in funding_ui.format_funding_view(view)
    state.clock += timedelta(seconds=1)
    assert funding_ui.read_funding_view(ACTOR,probe_forecast=True)["depletion"]["warning"] == "ALREADY_RECORDED"
    # Retired exact bridge evidence invalidates consent without raw IDs or any send.
    with db() as conn:
        conn.execute("DELETE FROM user_channel_bridge_tokens WHERE token=?",(token,))
    assert read_notification_preference(ACTOR)["state"] == "RECIPIENT_UNVERIFIED"
    assert not read_notification_preference(ACTOR)["opt_in"]
    state.balance = 2000
    state.clock += timedelta(seconds=1)
    assert funding_ui.read_funding_view(ACTOR,probe_forecast=True)["depletion"]["warning"] == "NOT_TRIGGERED"
    state.balance = 550
    state.clock += timedelta(seconds=1)
    fresh = funding_ui.read_funding_view(ACTOR,probe_forecast=True)
    assert fresh["warning_policy"]["warning"]["notification_state"] == "RECIPIENT_UNVERIFIED"
    # Disable from the exact canonical Telegram owner, even if former native proof expired.
    assert "не активно" in execute_intent(ACTOR,"telegram",f"/adfunding notify off 1 {pref['account_tag']}","9",private_recipient=str(ACTOR))
    assert not read_notification_preference(ACTOR)["opt_in"]
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM growth_funding_notification_preference").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM growth_funding_warning_evidence").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_notification_consent_telegram_requires_exact_private_sender(direct_fixture, monkeypatch):
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.growth_funding_notification_preference import read_notification_preference
    from services.messenger.entrypoints import register_user_entry
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    balance.probe_direct_balance(ACTOR)
    pref = read_notification_preference(ACTOR)
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    def msg(text, chat, kind="private"):
        return Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=chat,type=kind),
            from_user=User(id=ACTOR,is_bot=False,first_name="staff"),text=text)
    command = f"/adfunding notify on 0 {pref['account_tag']}"
    await ad_funding_cmd(msg(command, ACTOR, "group"))
    assert not answer.await_count
    await ad_funding_cmd(msg(command, ACTOR+1))
    assert not read_notification_preference(ACTOR)["opt_in"]
    await ad_funding_cmd(msg(command, ACTOR))
    assert read_notification_preference(ACTOR)["opt_in"]
    assert "Отправка не включена" in answer.await_args.args[0]
    # Simulate a recovered migration marker on an isolated fixture: existing
    # opted-in owner data must be retained, and columns must not be added twice.
    from services.db import tx
    from services.migrations.growth_funding_notification_preference_v1 import apply, NAME
    with db() as conn, tx(conn):
        conn.execute("DELETE FROM schema_migrations WHERE name=?", (NAME,))
        apply(conn)
        assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0] == 0
    assert read_notification_preference(ACTOR)["opt_in"]


def test_confirmed_account_currency_allows_only_local_planning_handoff(direct_fixture, monkeypatch):
    from services import growth_funding_requests as funding
    from services.growth_funding_account import read_funding_account, read_funding_account_identity
    from services.admin_growth_funding_intent import execute_intent
    state = direct_fixture
    monkeypatch.setattr(funding, "_now", lambda: state.clock)
    args = dict(actor_id=ACTOR, provider="yandex_direct", account_id="test-cabinet",
                amount_minor=50000, currency="RUB", idempotency_key="test-plan-identity")
    policy = current_budget_policy()
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**args)
    assert balance.probe_direct_balance(ACTOR)["state"] == "OBSERVED"
    identity = read_funding_account_identity(ACTOR, "yandex_direct", "test-cabinet", now=state.clock)
    assert identity["state"] == "RECENT_ACCOUNT_IDENTITY" and identity["account_currency"] == "RUB"
    capability = read_funding_account("yandex_direct", "test-cabinet")
    assert not capability.verified and capability.minimum_amount_minor is None and capability.maximum_amount_minor is None
    # Fresh balance never grants the hard provider request.
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_request(**args)
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args, "currency":"USD"})
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**{**args, "account_id":"other"})
    first = funding.prepare_funding_plan(**args)
    assert first["status"] == "planning_local_only" and first["manual_provider_url"] is None
    replay = funding.prepare_funding_plan(**args)
    assert replay["request_id"] == first["request_id"] and replay["confirmation_token"] != first["confirmation_token"]
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_plan(actor_id=ACTOR, request_id=first["request_id"], confirmation_token=first["confirmation_token"])
    with pytest.raises(PermissionError):
        funding.confirm_funding_plan(actor_id=ACTOR+1, request_id=first["request_id"], confirmation_token=replay["confirmation_token"])
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_request(actor_id=ACTOR, request_id=first["request_id"], confirmation_token=replay["confirmation_token"])
    plan = funding.confirm_funding_plan(actor_id=ACTOR, request_id=first["request_id"], confirmation_token=replay["confirmation_token"])
    assert plan["status"] == "planning_handoff_local_only" and plan["official_cabinet_url"] == "https://direct.yandex.ru/"
    assert plan["manual_provider_url"] is None and plan["credited_at"] is None
    assert funding.confirm_funding_plan(actor_id=ACTOR, request_id=first["request_id"], confirmation_token=replay["confirmation_token"])["official_cabinet_url"] is None
    with pytest.raises(funding.FundingRequestBlocked):
        funding.verify_funding_request(actor_id=ACTOR, request_id=first["request_id"])
    view = funding_ui.read_funding_view(ACTOR)
    rendered = funding_ui.format_funding_view(view)
    assert "Только локальный план" in rendered and "минимальная/максимальная сумма" in rendered
    assert "test-cabinet" not in rendered and "fixture-oauth-secret" not in rendered
    state.clock += timedelta(minutes=16)
    assert funding.read_funding_request(actor_id=ACTOR, request_id=first["request_id"])["official_cabinet_url"] is None
    assert funding.cancel_funding_request(actor_id=ACTOR, request_id=first["request_id"])["status"] == "cancelled"
    assert state.calls == ["balance"] and current_budget_policy() == policy
    with db() as conn:
        row = conn.execute("SELECT * FROM growth_funding_requests WHERE request_id=?", (first["request_id"],)).fetchone()
        assert row["request_kind"] == "planning_only" and row["status"] == "cancelled"
        assert row["external_transaction_digest"] is None and row["manual_provider_url"] is None and row["credited_at"] is None
        assert conn.execute("SELECT count(*) FROM growth_apply_requests").fetchone()[0] == 0
    assert "Запрос недоступен" in execute_intent(ACTOR,"telegram","/adfunding plan direct 500 RUB","17")
    assert state.calls == ["balance"]


def test_planning_concurrency_and_account_identity_conflict(direct_fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from services import growth_funding_requests as funding
    state = direct_fixture
    monkeypatch.setattr(funding, "_now", lambda: state.clock)
    balance.probe_direct_balance(ACTOR)
    args = dict(actor_id=ACTOR, provider="yandex_direct", account_id="test-cabinet",
                amount_minor=50000, currency="RUB", idempotency_key="test-concurrent-plan")
    gate=Barrier(2)
    def prepare(_):
        gate.wait(timeout=10)
        return funding.prepare_funding_plan(**args)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(prepare,(1,2)))
    assert results[0]["request_id"] == results[1]["request_id"]
    row=funding.prepare_funding_plan(**args)
    gate=Barrier(2)
    def confirm(_):
        gate.wait(timeout=10)
        return funding.confirm_funding_plan(actor_id=ACTOR,request_id=row["request_id"],confirmation_token=row["confirmation_token"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        result=list(pool.map(confirm,(1,2)))
    assert sum(item["official_cabinet_url"] == "https://direct.yandex.ru/" for item in result) == 1
    state.account_id = 43
    state.clock += timedelta(seconds=1)
    assert balance.probe_direct_balance(ACTOR)["state"] == "ACCOUNT_ID_CHANGED"
    assert funding.read_funding_request(actor_id=ACTOR,request_id=row["request_id"])["official_cabinet_url"] is None
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_plan(**args)
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM growth_funding_request_history WHERE reason='planning_generic_cabinet_handoff'").fetchone()[0] == 1
    assert state.calls == ["balance","balance"]


@pytest.mark.asyncio
async def test_planning_telegram_command_handoff_only(direct_fixture, monkeypatch):
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services import growth_funding_requests as funding
    from services.roles import ROLE_ADMIN, grant_role
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    grant_role(ACTOR, ROLE_ADMIN)
    set_perm(ACTOR, GROWTH_AD_BUDGET_PERMISSION, True)
    set_perm(ACTOR, "admin:growth:autopilot", True)
    state = direct_fixture
    monkeypatch.setattr(funding, "_now", lambda: state.clock)
    balance.probe_direct_balance(ACTOR)
    answer=AsyncMock()
    monkeypatch.setattr(Message,"answer",answer)
    def msg(text, mid, private=True):
        return Message(message_id=mid,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private" if private else "group"),
                       from_user=User(id=ACTOR,is_bot=False,first_name="staff"),text=text)
    await ad_funding_cmd(msg("/adfunding plan direct 500 RUB", 1, False))
    assert not answer.await_count
    await ad_funding_cmd(msg("/adfunding plan direct 500 RUB", 2))
    text=answer.await_args.args[0]
    assert "planning_local_only" in text and "не подтвердила допустимость" in text
    line=next(line for line in text.splitlines() if "/adfunding plan-confirm" in line)
    await ad_funding_cmd(msg(line.split(": ",1)[1],3))
    text=answer.await_args.args[0]
    assert "planning_handoff_local_only" in text and "не платёжная ссылка" in text
    assert "https://direct.yandex.ru/" in text
    assert state.calls == ["balance"]
    assert current_budget_policy().weekly_limit_minor == 500000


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
    from services.growth_funding_warnings import read_warning_policy
    settings = read_warning_policy(ACTOR)
    command = f"/adfunding policy recommend 600 0 {settings['account_tag']}"
    if platform == "vk":
        payload["object"]["message"]["text"] = command
    else:
        payload["message"]["body"]["text"] = command
    extracted["text"] = command
    assert _process_and_persist(platform=platform,event_key=key+"-policy",payload=payload,
        extracted=extracted,normalized_text=command,event_type=event_type)==(True,ACTOR,1)
    assert _process_and_persist(platform=platform,event_key=key+"-policy",payload=payload,
        extracted=extracted,normalized_text=command,event_type=event_type)==(False,0,0)
    assert read_warning_policy(ACTOR)["version"] == 1
    assert len(state.calls)==4  # policy command never probes providers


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


def test_local_plan_requires_same_credential_as_observed_identity(direct_fixture, monkeypatch):
    from pathlib import Path
    import os
    from services import growth_funding_requests as funding
    state=direct_fixture
    monkeypatch.setattr(funding,"_now",lambda:state.clock)
    balance.probe_direct_balance(ACTOR)
    args=dict(actor_id=ACTOR,provider="yandex_direct",account_id="test-cabinet",amount_minor=50000,currency="RUB",idempotency_key="rotate-plan")
    plan=funding.prepare_funding_plan(**args)
    path=Path(os.environ["GROWTH_YANDEX_OAUTH_TOKEN_FILE"])
    obj=json.loads(path.read_text())
    obj["access_token"]="synthetic-changed-token"
    path.write_text(json.dumps(obj))
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_plan(actor_id=ACTOR,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
    state.clock+=timedelta(seconds=1)
    balance.probe_direct_balance(ACTOR)
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_plan(actor_id=ACTOR,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
    assert funding.read_funding_request(actor_id=ACTOR,request_id=plan["request_id"])["status"]=="planning_local_only"
    assert state.calls==["balance","balance"]


@pytest.mark.parametrize("platform", ["telegram", "vk", "max"])
def test_warning_dispatch_readiness_is_local_and_never_queues(direct_fixture, platform):
    from services.growth_funding_notification_preference import read_notification_preference, change_notification_preference
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    state = direct_fixture
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    external = ACTOR
    if platform != "telegram":
        external = ACTOR + 100
        bridge = issue_bridge_token(ACTOR, target_platform=platform, created_from_platform="telegram",
                                    created_from_external_user_id=str(ACTOR))
        register_user_entry(external, platform=platform, external_user_id=str(external), start_payload="bridge_"+bridge)
    balance.probe_direct_balance(ACTOR)
    pref = read_notification_preference(ACTOR)
    tag = pref["account_tag"]
    assert pref["episode_state"] == "CONSENT_OFF"
    change_notification_preference(ACTOR, enabled=True, expected_version=0, account_tag=tag,
                                   platform=platform, private_recipient=str(external), source_id="fixture.1")
    assert read_notification_preference(ACTOR)["episode_state"] == "NO_RECOMMENDATION_POLICY"
    change_warning_policy(ACTOR, mode="recommend", threshold_minor=60000, expected_version=0, account_tag=tag)
    assert read_notification_preference(ACTOR)["episode_state"] == "NO_OPEN_WARNING"
    state.clock += timedelta(seconds=1)
    view = funding_ui.read_funding_view(ACTOR, probe_forecast=True)
    assert view["depletion"]["warning"] == "RECORDED"
    pref = view["notification_preference"]
    assert pref["episode_state"] == "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED"
    assert "ACCEPTANCE_RECONCILIATION_UNPROVEN" in pref["transport_blockers"]
    assert not any(pref[key] for key in ("delivery_supported", "delivery_queued", "delivered"))
    assert "безопасный транспорт не готов" in funding_ui.format_funding_view(view)
    calls = list(state.calls)
    assert read_notification_preference(ACTOR)["episode_state"] == "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED"
    state.clock += timedelta(seconds=121)
    assert read_notification_preference(ACTOR)["episode_state"] == "WARNING_EVIDENCE_STALE"
    assert state.calls == calls
    balance.probe_direct_balance(ACTOR)
    assert read_notification_preference(ACTOR)["episode_state"] == "WARNING_EVIDENCE_CHANGED"
    # Explicit revocation and new opt-in cannot retarget an existing warning.
    change_notification_preference(ACTOR, enabled=False, expected_version=1, account_tag=tag,
                                   platform="telegram", private_recipient=str(ACTOR), source_id="fixture.2")
    assert read_notification_preference(ACTOR)["episode_state"] == "CONSENT_OFF"
    change_notification_preference(ACTOR, enabled=True, expected_version=2, account_tag=tag,
                                   platform="telegram", private_recipient=str(ACTOR), source_id="fixture.3")
    assert read_notification_preference(ACTOR)["episode_state"] == "CONSENT_VERSION_CHANGED"
    state.account_id = 43
    state.clock += timedelta(seconds=1)
    assert balance.probe_direct_balance(ACTOR)["state"] == "ACCOUNT_ID_CHANGED"
    assert read_notification_preference(ACTOR)["episode_state"] == "CABINET_UNVERIFIED"
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM growth_funding_warning_evidence").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM growth_funding_requests").fetchone()[0] == 0


def _queue_warning(direct_fixture, monkeypatch, platform):
    from services.growth_funding_notification_preference import read_notification_preference, change_notification_preference
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    monkeypatch.setenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED", "1")
    state = direct_fixture
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    external = ACTOR
    if platform != "telegram":
        external = ACTOR + 100
        bridge = issue_bridge_token(ACTOR, target_platform=platform, created_from_platform="telegram",
                                    created_from_external_user_id=str(ACTOR))
        register_user_entry(external, platform=platform, external_user_id=str(external), start_payload="bridge_"+bridge)
    balance.probe_direct_balance(ACTOR)
    pref = read_notification_preference(ACTOR)
    tag = pref["account_tag"]
    change_notification_preference(ACTOR, enabled=True, expected_version=0, account_tag=tag,
                                   platform=platform, private_recipient=str(external), source_id="fixture.warn")
    change_warning_policy(ACTOR, mode="recommend", threshold_minor=60000, expected_version=0, account_tag=tag)
    state.clock += timedelta(seconds=1)
    view = funding_ui.read_funding_view(ACTOR, probe_forecast=True)
    assert view["depletion"]["warning"] == "RECORDED"
    assert view["notification_preference"]["dispatch_state"] == "QUEUED"
    rendered = funding_ui.format_funding_view(view)
    assert "в очередь доставки не добавлено" not in rendered and "Уведомление не отправлено" not in rendered
    assert "Предупреждение ожидает единственной попытки отправки" in rendered
    return str(external), tag


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "vk", "max"])
async def test_independent_warning_one_shot_concurrent_and_receipt(direct_fixture, monkeypatch, platform):
    import asyncio
    from services.messenger import delivery_pool, delivery_outbox
    from services.messenger.funding_warning_delivery import deliver, TEXT
    from services.growth_funding_notification_preference import read_notification_preference
    external, _ = _queue_warning(direct_fixture, monkeypatch, platform)
    # Legacy bulk claim API cannot claim the typed warning.
    assert not delivery_outbox.claim_due_deliveries()
    claims = await asyncio.gather(*[asyncio.to_thread(delivery_pool.claim_stream_head, platform=platform) for _ in range(2)])
    items = [item for item in claims if item is not None]
    assert len(items) == 1
    item = items[0]
    assert item.origin == "funding_warning" and item.attempts == 1
    receipt = (42 if platform == "vk" else {"recipient": {"chat_type": "dialog", "user_id": int(external)}, "body": {"mid": "synthetic_mid"}}
               if platform == "max" else SimpleNamespace(message_id=42, chat=SimpleNamespace(type="private", id=int(external))))
    sender = SimpleNamespace(send_text=AsyncMock(return_value=receipt))
    results = await asyncio.gather(deliver(item, sender), deliver(item, sender))
    assert sorted(results) == [False, True]
    assert sender.send_text.await_count == 1
    assert sender.send_text.await_args.args == (external, TEXT)
    assert read_notification_preference(ACTOR)["dispatch_state"] == "ACCEPTED"
    assert not read_notification_preference(ACTOR)["delivered"]
    assert delivery_pool.claim_stream_head(platform=platform) is None
    with db() as conn:
        row = conn.execute("SELECT dispatch_state,dispatch_receipt_digest FROM growth_funding_warning_evidence").fetchone()
        assert row["dispatch_state"] == "ACCEPTED" and len(row["dispatch_receipt_digest"]) == 64
        assert conn.execute("SELECT COUNT(*) FROM messenger_webhook_events").fetchone()[0] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["revoked", "foreign_receipt", "crash", "exception", "disabled"])
async def test_independent_warning_terminal_without_blind_retry(direct_fixture, monkeypatch, case):
    from services.messenger import delivery_pool, delivery_outbox
    from services.messenger.funding_warning_delivery import deliver
    from services.growth_funding_notification_preference import change_notification_preference, read_notification_preference
    external, tag = _queue_warning(direct_fixture, monkeypatch, "max")
    item = delivery_pool.claim_stream_head(platform="max")
    sender = SimpleNamespace(send_text=AsyncMock(return_value={"recipient": {"chat_type": "dialog", "user_id": int(external)+1}, "body": {"mid": "foreign"}}))
    if case == "revoked":
        change_notification_preference(ACTOR, enabled=False, expected_version=1, account_tag=tag,
                                       platform="telegram", private_recipient=str(ACTOR), source_id="fixture.off")
    elif case == "disabled":
        monkeypatch.delenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED")
        disabled_text = funding_ui.format_notification_preference(read_notification_preference(ACTOR))
        assert "режим выключен, отправка не разрешена" in disabled_text
        assert "ожидает единственной попытки отправки" not in disabled_text
    elif case == "crash":
        with db() as conn:
            conn.execute("UPDATE messenger_delivery_outbox SET locked_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", item.id))
        item = delivery_pool.claim_stream_head(platform="max")
        assert item.attempts == 2
    elif case == "exception":
        sender.send_text.side_effect = TimeoutError("synthetic uncertain")
    if case == "exception":
        with pytest.raises(TimeoutError):
            await deliver(item, sender)
        delivery_outbox.reschedule_delivery(item, "must_not_retry")
    else:
        assert not await deliver(item, sender)
    assert sender.send_text.await_count == int(case in {"foreign_receipt", "exception"})
    assert not delivery_pool.claim_stream_head(platform="max")
    with db() as conn:
        assert conn.execute("SELECT status FROM messenger_delivery_outbox").fetchone()[0] == "dead"
        expected = "BLOCKED" if case in {"revoked", "disabled"} else "UNKNOWN"
        assert conn.execute("SELECT dispatch_state FROM growth_funding_warning_evidence").fetchone()[0] == expected
        assert conn.execute("SELECT dispatch_receipt_digest FROM growth_funding_warning_evidence").fetchone()[0] is None
    assert not read_notification_preference(ACTOR)["delivered"]


@pytest.mark.asyncio
async def test_warning_provider_transport_one_shot_context_propagates_to_thread(monkeypatch):
    import asyncio
    from services.messenger.provider_transport import single_attempt_scope, _with_retries
    monkeypatch.setenv("MESSENGER_PROVIDER_RETRIES", "3")
    op = Mock(side_effect=TimeoutError("ambiguous response"))
    check = Mock()
    with single_attempt_scope(before_egress=check):
        with pytest.raises(TimeoutError):
            await asyncio.to_thread(_with_retries, op)
    assert op.call_count == check.call_count == 1
    denied = Mock(side_effect=PermissionError("revoked"))
    op.reset_mock()
    with single_attempt_scope(before_egress=denied):
        with pytest.raises(PermissionError):
            await asyncio.to_thread(_with_retries, op)
    assert denied.call_count == 1 and op.call_count == 0


@pytest.mark.asyncio
async def test_warning_attempt_transaction_failure_never_authorizes_provider(direct_fixture, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from services.messenger import delivery_pool, delivery_outbox, funding_warning_delivery as delivery
    _queue_warning(direct_fixture, monkeypatch, "max")
    item = delivery_pool.claim_stream_head(platform="max")
    sender = SimpleNamespace(send_text=AsyncMock())
    real_db = delivery.db

    @contextmanager
    def failed_transaction():
        with real_db() as conn:
            yield conn
            raise sqlite3.OperationalError("synthetic commit failure")

    monkeypatch.setattr(delivery, "db", failed_transaction)
    with pytest.raises(sqlite3.OperationalError):
        await delivery.deliver(item, sender)
    sender.send_text.assert_not_awaited()
    monkeypatch.setattr(delivery, "db", real_db)
    delivery_outbox.reschedule_delivery(item, "ambiguous_transaction")
    assert delivery_pool.claim_stream_head(platform="max") is None
    with db() as conn:
        assert conn.execute("SELECT dispatch_state FROM growth_funding_warning_evidence").fetchone()[0] == "UNKNOWN"


@pytest.mark.asyncio
async def test_warning_revoked_after_durable_reservation_never_egresses(direct_fixture, monkeypatch):
    from services.messenger import delivery_pool, funding_warning_delivery as delivery
    _queue_warning(direct_fixture, monkeypatch, "max")
    item = delivery_pool.claim_stream_head(platform="max")
    original = delivery._preflight

    def disable_after_reservation(claim):
        result = original(claim)
        assert result == "AUTHORIZED"
        monkeypatch.delenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED")
        return result

    monkeypatch.setattr(delivery, "_preflight", disable_after_reservation)
    sender = SimpleNamespace(send_text=AsyncMock())
    assert not await delivery.deliver(item, sender)
    sender.send_text.assert_not_awaited()
    assert delivery_pool.claim_stream_head(platform="max") is None
    with db() as conn:
        assert conn.execute("SELECT dispatch_state FROM growth_funding_warning_evidence").fetchone()[0] == "BLOCKED"


def test_warning_replayed_reservation_and_invalid_terminal_receipt(direct_fixture, monkeypatch):
    from services.messenger import delivery_pool, funding_warning_delivery as delivery
    external, _ = _queue_warning(direct_fixture, monkeypatch, "telegram")
    item = delivery_pool.claim_stream_head(platform="telegram")
    event_id = delivery._event_id(item.event_key)
    with db() as conn:
        assert not delivery.enqueue_locked(conn, ACTOR, event_id)
        assert not delivery.enqueue_locked(conn, ACTOR, "not-a-warning")
    with pytest.raises(ValueError, match="invalid warning terminal state"):
        delivery.finish(item, "ACCEPTED", "invalid")
    with pytest.raises(ValueError, match="invalid warning terminal state"):
        delivery.finish(item, "BLOCKED", "a" * 64)
    assert delivery.receipt_digest("telegram", external, SimpleNamespace(message_id=7, chat=SimpleNamespace(type="group", id=int(external)))) is None
    assert delivery.receipt_digest("telegram", external, SimpleNamespace(message_id=True, chat=SimpleNamespace(type="private", id=int(external)))) is None
    assert delivery.receipt_digest("vk", external, True) is None
    assert delivery.receipt_digest("unknown", external, 7) is None
    assert delivery._preflight(item) == "AUTHORIZED"
    assert delivery.finish(item, "UNKNOWN")
    assert not delivery.finish(item, "UNKNOWN")
    assert delivery._preflight(item) == "REPLAY"


@pytest.mark.asyncio
async def test_warning_lease_replaced_between_reservation_and_egress(direct_fixture, monkeypatch):
    from services.messenger import delivery_pool, funding_warning_delivery as delivery
    _queue_warning(direct_fixture, monkeypatch, "max")
    item = delivery_pool.claim_stream_head(platform="max")
    assert delivery._preflight(item) == "AUTHORIZED"
    with db() as conn:
        conn.execute("UPDATE messenger_delivery_outbox SET locked_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", item.id))
    successor = delivery_pool.claim_stream_head(platform="max")
    assert successor.attempts == 2
    with pytest.raises(delivery.WarningEgressBlocked, match="funding_warning_identity_changed"):
        delivery._check_egress(item)
    sender = SimpleNamespace(send_text=AsyncMock())
    assert not await delivery.deliver(successor, sender)
    sender.send_text.assert_not_awaited()
    with db() as conn:
        assert conn.execute("SELECT dispatch_state FROM growth_funding_warning_evidence").fetchone()[0] == "UNKNOWN"


def _monitor_owner(direct_fixture, monkeypatch):
    from services.growth_funding_notification_preference import read_notification_preference, change_notification_preference
    from services.growth_funding_warnings import read_warning_policy, change_warning_policy
    from services.messenger.entrypoints import register_user_entry
    monkeypatch.setenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED", "1")
    monkeypatch.setenv("GROWTH_FUNDING_MONITOR_ENABLED", "1")
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    balance.probe_direct_balance(ACTOR)
    tag = read_warning_policy(ACTOR)["account_tag"]
    change_notification_preference(ACTOR, enabled=True, expected_version=0, account_tag=tag,
                                   platform="telegram", private_recipient=str(ACTOR), source_id="fixture.monitor")
    change_warning_policy(ACTOR, mode="recommend", threshold_minor=60000, expected_version=0, account_tag=tag)
    assert read_notification_preference(ACTOR)["recipient_verified"]
    direct_fixture.clock += timedelta(seconds=1)
    direct_fixture.calls.clear()
    return tag


@pytest.mark.asyncio
async def test_scheduled_funding_warning_existing_scheduler_and_durable_hour_claim(direct_fixture, monkeypatch):
    import asyncio
    from services import growth_funding_warnings as warnings, scheduler
    from services.messenger import delivery_pool
    from services.growth_funding_notification_preference import read_notification_preference
    _monitor_owner(direct_fixture, monkeypatch)
    assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "AWAITING_CHECK"
    # Actual current scheduler owner launches an isolated read-only cycle;
    # neither provider calls nor notification transport are live here.
    await scheduler._run_growth_commercial_cycle_tick()
    assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "RECORDED"
    first_calls = list(direct_fixture.calls)
    assert first_calls.count("balance") == 1 and first_calls.count("report") == 1
    assert (await asyncio.gather(*[asyncio.to_thread(warnings.run_scheduled_funding_warning) for _ in range(3)])) == ["ALREADY_CHECKED"] * 3
    assert direct_fixture.calls == first_calls
    assert read_notification_preference(ACTOR)["dispatch_state"] == "QUEUED"
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox WHERE origin='funding_warning'").fetchone()[0] == 1
    item = delivery_pool.claim_stream_head(platform="telegram")
    assert item.origin == "funding_warning" and item.attempts == 1
    assert "Фоновая сверка Директа" in funding_ui.format_funding_view(funding_ui.read_funding_view(ACTOR))
    assert "проверка" in funding_ui.format_funding_view(funding_ui.read_funding_view(ACTOR))


@pytest.mark.parametrize("block", ["flag", "delivery_off", "consent", "policy", "credential", "role"])
def test_scheduled_funding_monitor_no_external_calls_without_current_authority(direct_fixture, monkeypatch, block):
    from services import growth_funding_warnings as warnings
    from services.growth_funding_notification_preference import change_notification_preference
    tag = _monitor_owner(direct_fixture, monkeypatch)
    if block == "flag":
        monkeypatch.delenv("GROWTH_FUNDING_MONITOR_ENABLED")
    elif block == "delivery_off":
        monkeypatch.delenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED")
    elif block == "policy":
        warnings.change_warning_policy(ACTOR, mode="manual", threshold_minor=None, expected_version=1, account_tag=tag)
    elif block == "consent":
        change_notification_preference(ACTOR, enabled=False, expected_version=1, account_tag=tag,
                                     platform="telegram", private_recipient=str(ACTOR), source_id="fixture.monitor.off")
    elif block == "credential":
        import os
        from pathlib import Path
        path = Path(os.environ["GROWTH_YANDEX_OAUTH_TOKEN_FILE"])
        data = json.loads(path.read_text())
        data["access_token"] = "rotated-fixture"
        path.write_text(json.dumps(data))
    else:
        monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:False)
    assert warnings.run_scheduled_funding_warning() in {"DISABLED", "NOT_AUTHORIZED"}
    assert not direct_fixture.calls
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox").fetchone()[0] == 0


def test_scheduled_monitor_revoked_during_provider_read_and_no_retry(direct_fixture, monkeypatch):
    from services import growth_funding_warnings as warnings
    from services.growth_funding_notification_preference import change_notification_preference
    tag = _monitor_owner(direct_fixture, monkeypatch)
    def revoke():
        change_notification_preference(ACTOR, enabled=False, expected_version=1, account_tag=tag,
                                     platform="telegram", private_recipient=str(ACTOR), source_id="fixture.midflight")
    direct_fixture.mutation = revoke
    assert warnings.run_scheduled_funding_warning() == "UNVERIFIED"
    assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "NOT_AUTHORIZED"
    calls = list(direct_fixture.calls)
    assert "report" in calls
    assert warnings.run_scheduled_funding_warning() == "NOT_AUTHORIZED"
    assert direct_fixture.calls == calls
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_funding_warning_evidence").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox").fetchone()[0] == 0


def test_scheduled_funding_monitor_concurrent_first_claim_and_next_hour(direct_fixture, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from services import growth_funding_warnings as warnings
    from zoneinfo import ZoneInfo
    state = direct_fixture
    state.clock = state.clock.astimezone(ZoneInfo("Europe/Moscow")).replace(hour=12, minute=0, second=0).astimezone(timezone.utc)
    _monitor_owner(state, monkeypatch)
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda _: warnings.run_scheduled_funding_warning(), range(3)))
    assert sorted(results) == ["ALREADY_CHECKED", "ALREADY_CHECKED", "RECORDED"]
    assert state.calls.count("balance") == state.calls.count("report") == 1
    # A new hour can update evidence but never creates a second warning episode.
    state.clock += timedelta(hours=1)
    assert warnings.run_scheduled_funding_warning() == "ALREADY_RECORDED"
    assert state.calls.count("balance") == state.calls.count("report") == 2
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_funding_warning_evidence").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox WHERE origin='funding_warning'").fetchone()[0] == 1


def test_scheduled_funding_monitor_storage_failure_and_malformed_status(direct_fixture, monkeypatch):
    import sqlite3
    from contextlib import contextmanager
    from services import growth_funding_warnings as warnings, growth_autopilot
    _monitor_owner(direct_fixture, monkeypatch)
    real_db = warnings.db
    @contextmanager
    def unavailable():
        raise sqlite3.OperationalError("isolated failure")
        yield
    with monkeypatch.context() as m:
        m.setattr(warnings, "db", unavailable)
        assert warnings.run_scheduled_funding_warning() == "UNAVAILABLE"
        assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "UNAVAILABLE"
    with monkeypatch.context() as m:
        m.setattr(growth_autopilot, "build_provider_depletion_forecast", Mock(side_effect=OSError("isolated failure")))
        assert warnings.run_scheduled_funding_warning() == "UNAVAILABLE"
        assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "UNAVAILABLE"
        assert warnings.run_scheduled_funding_warning() == "ALREADY_CHECKED"
    with real_db() as conn:
        conn.execute("UPDATE engine_state SET value=? WHERE key=?", ("[]", warnings._MONITOR_KEY))
    assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "UNAVAILABLE"
    with real_db() as conn:
        conn.execute("UPDATE engine_state SET value=? WHERE key=?", ("{invalid", warnings._MONITOR_KEY))
    assert warnings.funding_monitor_snapshot(ACTOR)["state"] == "UNAVAILABLE"
    assert not direct_fixture.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("activity_unavailable", [False, True])
async def test_owner_autopilot_same_read_only_report_three_messengers(direct_fixture, monkeypatch, activity_unavailable):
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services import growth_autopilot
    from services.messenger import admin_growth_budget
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from services import growth_funding_requests
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    balance.probe_direct_balance(ACTOR)
    calls=list(direct_fixture.calls)
    with db() as conn:
        request_id = conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,
                payload_json,policy_json,status,mode,dispatch_allowed,requested_by,requested_at)
                VALUES('native-owner-backlog','campaign_pause','yandex_direct','private campaign','{}','{}','approved',
                'approval_only',0,?,'2026-12-01T10:00:00+00:00') RETURNING id""", (ACTOR,)).fetchone()[0]
        conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,claimed_at)
                VALUES(?,?, 'private-target','unknown','{}','2026-12-01T10:00:00+00:00')""", (request_id,ACTOR))
    if activity_unavailable:
        original = growth_autopilot._fetch_rows
        monkeypatch.setattr(growth_autopilot, "_fetch_rows", lambda sql, params=(): None if "FROM events " in sql or "FROM demo_events " in sql or "FROM admin_ad_links" in sql else original(sql, params))
    result=growth_autopilot.build_owner_autopilot_report(ACTOR)
    if activity_unavailable:
        assert "/start: недоступно" in result and "реестр рекламных ссылок: недоступен" in result
    marker = f"Требует внимания #{request_id}"
    assert marker in result and "неопределено 1" in result and "private campaign" not in result and "private-target" not in result
    assert "Последнее подтверждённое наблюдение: 550.00 RUB" in result
    assert "Не текущие средства" in result and "Рекламный лимит не является балансом" in result
    assert "генерации" in result and "private@example.invalid" not in result and "fixture-oauth-secret" not in result
    mount = AsyncMock()
    monkeypatch.setattr("handlers.admin.is_platform_admin", lambda uid: uid == ACTOR)
    monkeypatch.setattr(Message, "answer", mount)
    message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private"),
                    from_user=User(id=ACTOR,is_bot=False,first_name="fixture"),text="/adfunding autopilot")
    await ad_funding_cmd(message)
    assert mount.await_count
    tg="\n".join(call.args[0] for call in mount.await_args_list)
    assert "550.00 RUB" in tg and "Рекламный лимит не является балансом" in tg and marker in tg
    if activity_unavailable:
        assert "/start: недоступно" in tg and "реестр рекламных ссылок: недоступен" in tg
    for platform, external in (("vk", ACTOR+3), ("max", ACTOR+4)):
        bridge=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
        register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+bridge)
        text="/adfunding autopilot"
        payload=({"object":{"message":{"from_id":external,"peer_id":external,"text":text}}} if platform=="vk"
            else {"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":text}}})
        actor,pages=admin_growth_budget.handle_native_budget_command(platform=platform,payload=payload,
            extracted={"external_user_id":str(external)},text=text)
        assert actor==ACTOR and all(page.meta["commercial_surface"]=="advertising_funding" for page in pages)
        native_text = "\n".join(page.text for page in pages)
        assert "550.00 RUB" in native_text and marker in native_text and "private campaign" not in native_text
        if activity_unavailable:
            assert "/start: недоступно" in native_text and "реестр рекламных ссылок: недоступен" in native_text
    assert direct_fixture.calls==calls
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_funding_requests").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM messenger_delivery_outbox").fetchone()[0]==0
    import os
    from pathlib import Path
    path=Path(os.environ["GROWTH_YANDEX_OAUTH_TOKEN_FILE"])
    token=json.loads(path.read_text())
    token["access_token"]="changed-secret"
    path.write_text(json.dumps(token))
    assert "550.00 RUB" not in growth_autopilot.build_owner_autopilot_report(ACTOR)
    monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:False)
    with pytest.raises(PermissionError):
        growth_autopilot.build_owner_autopilot_report(ACTOR)
    assert direct_fixture.calls==calls


@pytest.mark.asyncio
async def test_owner_autopilot_private_funding_button_uses_same_actual_projection(direct_fixture, monkeypatch):
    from handlers.admin_reports import growth_autopilot as handler
    from services.messenger.entrypoints import register_user_entry
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    balance.probe_direct_balance(ACTOR)
    calls=list(direct_fixture.calls)
    edit,answer=AsyncMock(),AsyncMock()
    monkeypatch.setattr(handler,"safe_edit_report",edit)
    monkeypatch.setattr(handler,"safe_answer_callback",answer)
    cb=SimpleNamespace(data="admin:growth:autopilot:funding:advisory",from_user=SimpleNamespace(id=ACTOR),
                       message=SimpleNamespace(chat=SimpleNamespace(type="private")))
    ctx=SimpleNamespace(uid=ACTOR)
    assert await handler.run(cb,None,ctx,None)
    assert "550.00 RUB" in edit.await_args.args[1] and "Рекламный лимит не является балансом" in edit.await_args.args[1]
    cb.message.chat.type="group"
    assert await handler.run(cb,None,ctx,None)
    assert edit.await_count==1 and answer.await_count==1
    assert direct_fixture.calls==calls


def _budget_monitor_fixture(state, monkeypatch):
    """Real adapter parser: all provider HTTP is replaced with synthetic rows."""
    from services import growth_budget_notifications as notices
    from services.messenger.entrypoints import register_user_entry
    monkeypatch.setenv("GROWTH_BUDGET_WARNING_DELIVERY_ENABLED", "1")
    monkeypatch.setenv("GROWTH_BUDGET_WARNING_MONITOR_ENABLED", "1")
    monkeypatch.delenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED", raising=False)
    monkeypatch.delenv("GROWTH_FUNDING_MONITOR_ENABLED", raising=False)
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    balance.probe_direct_balance(ACTOR)
    state.inventory[0]["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"] = 3_000_000_000
    state.week_costs = ["3000.00", "1000.00"]
    previous = balance.requests.post
    def post(url, *, json, **kwargs):
        if url.endswith("/reports") and json["params"]["FieldNames"] == ["CampaignId","Impressions","Clicks","Cost"]:
            assert json["params"]["IncludeVAT"] == "YES"
            day = state.clock.astimezone(balance.ZoneInfo("Europe/Moscow")).date()
            criteria = json["params"]["SelectionCriteria"]
            assert criteria["DateFrom"] == (day-timedelta(days=day.weekday())).isoformat()
            assert criteria["DateTo"] == day.isoformat()
            state.calls.append("weekly")
            if state.mutation is not None:
                state.mutation()
            body = "CampaignId\tImpressions\tClicks\tCost\n765\t1\t1\t"+state.week_costs[0]
            if state.omission is None:
                body += "\n766\t1\t1\t"+state.week_costs[1]
            return SimpleNamespace(status_code=state.report_code, content=body.encode())
        return previous(url, json=json, **kwargs)
    monkeypatch.setattr(balance.requests,"post",post)
    state.calls.clear()
    return notices


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["telegram", "vk", "max"])
async def test_budget_warning_native_consent_real_monitor_and_sole_delivery(direct_fixture, monkeypatch, platform):
    import asyncio
    from aiogram.types import Chat, Message, User
    from handlers.admin import ad_funding_cmd
    from services.messenger import admin_growth_budget, delivery_pool, delivery_outbox, funding_warning_delivery
    from services.messenger.bridge import issue_bridge_token
    from services.messenger.entrypoints import register_user_entry
    from services.growth_funding_notification_preference import read_notification_preference
    notices = _budget_monitor_fixture(direct_fixture, monkeypatch)
    state = direct_fixture
    external = ACTOR
    if platform != "telegram":
        external += 33
        bridge=issue_bridge_token(ACTOR,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
        register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+bridge)
    tag = notices.read_preference(ACTOR)["account_tag"]
    assert notices.run_scheduled_budget_warning() == "NOT_AUTHORIZED"
    assert not state.calls
    command = f"/adfunding budget-notify on 0 {tag}"
    if platform == "telegram":
        mount = AsyncMock()
        monkeypatch.setattr("handlers.admin.is_platform_admin", lambda uid: uid == ACTOR)
        monkeypatch.setattr(Message, "answer", mount)
        message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=ACTOR,type="private"),
                        from_user=User(id=ACTOR,is_bot=False,first_name="fixture"),text=command)
        await ad_funding_cmd(message)
        assert mount.await_count
    else:
        payload=({"object":{"message":{"id":4,"from_id":external,"peer_id":external,"text":command}}} if platform=="vk"
            else {"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":command,"mid":"fixture.4"}}})
        actor,pages=admin_growth_budget.handle_native_budget_command(platform=platform,payload=payload,
            extracted={"external_user_id":str(external)},text=command)
        assert actor==ACTOR and "активно" in "\n".join(page.text for page in pages)
    assert notices.read_preference(ACTOR)["platform"] == platform
    assert not read_notification_preference(ACTOR)["consent_saved"]  # distinct purpose
    result = await asyncio.gather(*[asyncio.to_thread(notices.run_scheduled_budget_warning) for _ in range(2)])
    assert sorted(result)==["ALREADY_CHECKED", "RECORDED"]
    assert state.calls==["inventory","weekly","inventory"]  # no second balance or duplicate report
    assert not delivery_outbox.claim_due_deliveries()
    receipt = (42 if platform == "vk" else {"recipient":{"chat_type":"dialog","user_id":external},"body":{"mid":"synthetic-mid"}}
               if platform == "max" else SimpleNamespace(message_id=42,chat=SimpleNamespace(type="private",id=external)))
    sender = SimpleNamespace(send_text=AsyncMock(return_value=receipt))
    for _ in range(2):
        item = delivery_pool.claim_stream_head(platform=platform)
        assert item.origin=="funding_warning" and item.event_key.startswith("budget-warning:")
        sent = await asyncio.gather(funding_warning_delivery.deliver(item,sender),funding_warning_delivery.deliver(item,sender))
        assert sorted(sent)==[False,True]
    assert sender.send_text.await_count==2
    messages=[call.args[1] for call in sender.send_text.await_args_list]
    assert any("Фактические расходы достигли 80%" in text for text in messages)
    assert any("Расходы с обязательствами достигли 90%" in text for text in messages)
    assert all(call.args[0]==str(external) and "/adbudget" in call.args[1] for call in sender.send_text.await_args_list)
    assert delivery_pool.claim_stream_head(platform=platform) is None
    assert notices.run_scheduled_budget_warning()=="ALREADY_CHECKED"
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_budget_warning_evidence WHERE dispatch_state='ACCEPTED'").fetchone()[0]==2
        assert conn.execute("SELECT COUNT(*) FROM growth_funding_warning_evidence").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_funding_requests").fetchone()[0]==0


@pytest.mark.parametrize("reason", ["disabled", "exclusive", "portfolio", "role", "oauth", "unknown_execution", "omitted", "midflight_revoke"])
def test_budget_warning_never_claims_or_sends_unverified_portfolio(direct_fixture, monkeypatch, reason):
    import os
    from pathlib import Path
    notices=_budget_monitor_fixture(direct_fixture,monkeypatch)
    state=direct_fixture
    tag=notices.read_preference(ACTOR)["account_tag"]
    notices.change_preference(ACTOR,enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    if reason=="disabled":
        monkeypatch.delenv("GROWTH_BUDGET_WARNING_MONITOR_ENABLED")
    elif reason=="exclusive":
        monkeypatch.setattr(notices,"exclusive_candidate_enabled",lambda:True)
    elif reason=="portfolio":
        monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID","unverified")
    elif reason=="role":
        monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:False)
    elif reason=="oauth":
        token=Path(os.environ["GROWTH_YANDEX_OAUTH_TOKEN_FILE"])
        content=json.loads(token.read_text());content["access_token"]="rotated";token.write_text(json.dumps(content))
    elif reason=="unknown_execution":
        with db() as conn:
            request_id=conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,policy_json,status,mode,dispatch_allowed,requested_by,requested_at)
                VALUES('budget-warning-unknown','budget_change','yandex_direct','fixture','{}','{}','approved','approval_only',0,?,'2026-12-01T10:00:00+00:00') RETURNING id""",(ACTOR,)).fetchone()[0]
            conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,claimed_at)
                VALUES(?,?,'fixture','unknown','{}','2026-12-01T10:00:00+00:00')""",(request_id,ACTOR))
    elif reason=="omitted":
        state.omission=True
    else:
        state.mutation=lambda:notices.change_preference(ACTOR,enabled=False,expected_version=1,account_tag=tag,
           platform="telegram",private_recipient=str(ACTOR),source_id="fixture.off")
    status=notices.run_scheduled_budget_warning()
    assert status in {"DISABLED","NOT_AUTHORIZED","UNVERIFIED"}
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_budget_warning_evidence").fetchone()[0]==0
        assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0]==0
        claimed=conn.execute("SELECT count(*) FROM engine_state WHERE key=?",(notices._MONITOR_KEY,)).fetchone()[0]
        assert claimed==int(reason in {"omitted","midflight_revoke"})
    if reason not in {"omitted","midflight_revoke"}:
        assert not state.calls
    else:
        assert state.calls.count("weekly")==1
        notices.run_scheduled_budget_warning()
        assert state.calls.count("weekly")==1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["stale", "revoked", "oauth", "policy", "portfolio", "ambiguous"])
async def test_budget_warning_revalidation_and_no_retry(direct_fixture,monkeypatch,reason):
    import os
    from pathlib import Path
    from services import growth_budget_reservations as budget
    from services.messenger import delivery_pool,delivery_outbox,funding_warning_delivery
    notices=_budget_monitor_fixture(direct_fixture,monkeypatch)
    state=direct_fixture
    tag=notices.read_preference(ACTOR)["account_tag"]
    notices.change_preference(ACTOR,enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    assert notices.run_scheduled_budget_warning()=="RECORDED"
    item=delivery_pool.claim_stream_head(platform="telegram")
    sender=SimpleNamespace(send_text=AsyncMock(return_value=SimpleNamespace(message_id=7,chat=SimpleNamespace(type="private",id=ACTOR))))
    if reason=="stale":
        state.clock+=timedelta(seconds=121)
    elif reason=="revoked":
        notices.change_preference(ACTOR,enabled=False,expected_version=1,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.off")
    elif reason=="oauth":
        token=Path(os.environ["GROWTH_YANDEX_OAUTH_TOKEN_FILE"])
        content=json.loads(token.read_text());content["access_token"]="rotated";token.write_text(json.dumps(content))
    elif reason=="policy":
        budget.change_budget_policy(expected_version=1,actor_id=ACTOR,weekly_limit_minor=600000)
    elif reason=="portfolio":
        monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID","unverified")
    else:
        sender.send_text.side_effect=TimeoutError("synthetic ambiguity")
    if reason=="ambiguous":
        with pytest.raises(TimeoutError):
            await funding_warning_delivery.deliver(item,sender)
        delivery_outbox.reschedule_delivery(item,"never retry")
    else:
        assert not await funding_warning_delivery.deliver(item,sender)
    assert sender.send_text.await_count==int(reason=="ambiguous")
    with db() as conn:
        evidence_id=item.event_key.split(":",1)[1]
        assert conn.execute("SELECT dispatch_state FROM growth_budget_warning_evidence WHERE warning_id=?",(evidence_id,)).fetchone()[0]==("UNKNOWN" if reason=="ambiguous" else "BLOCKED")
    assert not await funding_warning_delivery.deliver(item,sender) if reason!="ambiguous" else not funding_warning_delivery.finish(item,"UNKNOWN")


def test_budget_warning_uses_current_evidence_then_highest_band_once_per_week_and_policy(direct_fixture, monkeypatch):
    from services import growth_budget_reservations as budget
    local = direct_fixture.clock.astimezone(balance.ZoneInfo("Europe/Moscow"))
    direct_fixture.clock = (local-timedelta(days=local.weekday())).replace(hour=10,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
    notices=_budget_monitor_fixture(direct_fixture,monkeypatch)
    state=direct_fixture
    tag=notices.read_preference(ACTOR)["account_tag"]
    notices.change_preference(ACTOR,enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    adapter=balance._adapter()
    budget.record_weekly_observation(account=adapter.account,observed_at=state.clock,confirmed_expenses_minor=400000,active_commitments_minor=65000,digest="a"*64,
        credential_digest=budget.budget_credential_digest(adapter.account,adapter.token))
    assert notices.run_scheduled_budget_warning()=="RECORDED"
    assert not state.calls
    # Advance to the next UTC claim hour, but remain in the same MSK week.
    state.clock+=timedelta(hours=1)
    assert budget.week_start(state.clock)==budget.week_start(state.clock-timedelta(hours=1))
    state.week_costs=["2000.00","1000.00"]
    assert notices.run_scheduled_budget_warning()=="NO_NEW_BAND" # lower bands never backfill
    state.clock+=timedelta(hours=1)
    state.week_costs=["4500.00","1000.00"]
    assert notices.run_scheduled_budget_warning()=="RECORDED"
    with db() as conn:
        assert sorted((r[0],r[1]) for r in conn.execute("SELECT metric,band FROM growth_budget_warning_evidence").fetchall())==[("allocated",90),("allocated",100),("spent",80),("spent",100)]


def test_budget_consent_cabinet_binding_other_owner_version_and_revocation(direct_fixture, monkeypatch):
    from services import growth_budget_notifications as notices
    from services.messenger.entrypoints import register_user_entry
    assert not notices.read_preference(ACTOR)["available"]
    assert "budget-notify on|off" not in notices.format_preference(notices.read_preference(ACTOR))
    state=direct_fixture
    notices=_budget_monitor_fixture(state,monkeypatch)
    tag=notices.read_preference(ACTOR)["account_tag"]
    args=dict(enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    for overrides in ({"source_id":""},{"expected_version":-1},{"account_tag":"f"*24},{"expected_version":1}):
        with pytest.raises(ValueError):
            notices.change_preference(ACTOR,**{**args,**overrides})
    with pytest.raises(PermissionError):
        notices.change_preference(ACTOR,**{**args,"private_recipient":str(ACTOR+1)})
    assert notices.change_preference(ACTOR,**{**args,"enabled":False})["version"]==0
    assert notices.change_preference(ACTOR,**args)["version"]==1
    assert notices.change_preference(ACTOR,**{**args,"expected_version":1})["version"]==1
    other=ACTOR+1
    register_user_entry(other,platform="telegram",external_user_id=str(other))
    monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:uid in {ACTOR,other})
    monkeypatch.setattr("services.growth_autopilot._require_provider_report",lambda uid:uid in {ACTOR,other})
    assert not notices.read_preference(other)["available"] and notices.read_preference(other)["account_tag"] is None
    with pytest.raises(PermissionError):
        notices.change_preference(other,**{**args,"expected_version":1,"private_recipient":str(other)})
    assert notices.run_scheduled_budget_warning()=="RECORDED"
    rendered=notices.format_preference(notices.read_preference(ACTOR))
    assert "расходы с обязательствами ≥90%: ожидает" in rendered
    off={**args,"enabled":False,"expected_version":1}
    assert not notices.change_preference(ACTOR,**off)["opt_in"]
    assert notices.change_preference(ACTOR,**{**off,"expected_version":2})["version"]==2
    assert notices.run_scheduled_budget_warning()=="NOT_AUTHORIZED"


@pytest.mark.parametrize("case", ["balance_conflict", "expired_report", "changed_before_record", "missing_policy", "db_unavailable", "record_blocked", "record_db_unavailable"])
def test_budget_monitor_fail_closed_before_persistence_and_claim_no_retry(direct_fixture,monkeypatch,case):
    import sqlite3
    from services import growth_budget_reservations as budget
    direct_fixture.clock=direct_fixture.clock.replace(minute=10,second=0,microsecond=0)
    notices=_budget_monitor_fixture(direct_fixture,monkeypatch)
    state=direct_fixture
    tag=notices.read_preference(ACTOR)["account_tag"]
    notices.change_preference(ACTOR,enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    if case=="balance_conflict":
        state.clock+=timedelta(minutes=16)
        state.account_id+=1
    elif case=="expired_report":
        def expire():
            state.clock+=timedelta(seconds=121)
        state.mutation=expire
    elif case=="changed_before_record":
        real=budget.record_weekly_observation
        def revoke(**kwargs):
            notices.change_preference(ACTOR,enabled=False,expected_version=1,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.off")
            return real(**kwargs)
        monkeypatch.setattr(budget,"record_weekly_observation",revoke)
    elif case=="missing_policy":
        def missing(*_):
            raise budget.BudgetAdmissionBlocked("synthetic missing policy")
        monkeypatch.setattr(budget,"_policy_in_conn",missing)
    elif case=="db_unavailable":
        monkeypatch.setattr(notices,"db",Mock(side_effect=sqlite3.OperationalError("synthetic unavailable")))
    elif case=="record_blocked":
        monkeypatch.setattr(budget,"record_weekly_observation",Mock(side_effect=budget.BudgetAdmissionBlocked("synthetic contention")))
    else:
        monkeypatch.setattr(budget,"record_weekly_observation",Mock(side_effect=sqlite3.OperationalError("synthetic unavailable")))
    status=notices.run_scheduled_budget_warning()
    assert status in {"UNVERIFIED","NOT_AUTHORIZED","UNAVAILABLE"}
    with db() as conn:
        assert conn.execute("SELECT count(*) FROM growth_budget_warning_evidence").fetchone()[0]==0
        assert conn.execute("SELECT count(*) FROM growth_budget_weekly_observation").fetchone()[0]==0
        assert conn.execute("SELECT count(*) FROM messenger_delivery_outbox").fetchone()[0]==0
    calls=list(state.calls)
    notices.run_scheduled_budget_warning()
    assert state.calls==calls


@pytest.mark.asyncio
async def test_budget_warning_stale_new_observation_and_revocation_after_reservation(direct_fixture,monkeypatch):
    from services import growth_budget_reservations as budget
    from services.messenger import delivery_pool, funding_warning_delivery as delivery
    notices=_budget_monitor_fixture(direct_fixture,monkeypatch)
    state=direct_fixture
    tag=notices.read_preference(ACTOR)["account_tag"]
    notices.change_preference(ACTOR,enabled=True,expected_version=0,account_tag=tag,platform="telegram",private_recipient=str(ACTOR),source_id="fixture.on")
    assert notices.run_scheduled_budget_warning()=="RECORDED"
    item=delivery_pool.claim_stream_head(platform="telegram")
    assert delivery._preflight(item)=="AUTHORIZED"
    adapter=balance._adapter()
    state.clock+=timedelta(seconds=1)
    budget.record_weekly_observation(account=adapter.account,observed_at=state.clock,confirmed_expenses_minor=400000,active_commitments_minor=65000,digest="a"*64,
        credential_digest=budget.budget_credential_digest(adapter.account,adapter.token))
    with pytest.raises(delivery.WarningEgressBlocked):
        delivery._check_egress(item)
    assert delivery.finish(item,"BLOCKED")
    next_item=delivery_pool.claim_stream_head(platform="telegram")
    sender=SimpleNamespace(send_text=AsyncMock())
    assert not await delivery.deliver(next_item,sender)
    sender.send_text.assert_not_awaited()
    assert delivery_pool.claim_stream_head(platform="telegram") is None
    assert "отправка заблокирована" in notices.format_preference(notices.read_preference(ACTOR))


def test_budget_observation_from_previous_moscow_day_is_not_alert_evidence(direct_fixture,monkeypatch):
    from services import growth_budget_reservations as budget
    state=direct_fixture
    local=state.clock.astimezone(balance.ZoneInfo("Europe/Moscow"))
    state.clock=(local-timedelta(days=local.weekday())+timedelta(days=2)).replace(hour=0,minute=0,second=30).astimezone(timezone.utc)
    notices=_budget_monitor_fixture(state,monkeypatch)
    adapter=balance._adapter()
    budget.record_weekly_observation(account=adapter.account,observed_at=state.clock-timedelta(seconds=60),confirmed_expenses_minor=400000,
        active_commitments_minor=60000,digest="a"*64,credential_digest=budget.budget_credential_digest(adapter.account,adapter.token))
    with db() as conn:
        assert notices._observation(conn,adapter,budget.current_budget_policy(),state.clock) is None
    with pytest.raises(ValueError):
        notices.warning_text("missing")
