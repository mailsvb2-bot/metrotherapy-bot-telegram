from __future__ import annotations

import copy
import json
from uuid import uuid4
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import requests

from config.settings import settings
from handlers import admin
from services import growth_apply_gateway as gateway, growth_yandex_campaigns as direct
from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, GROWTH_AD_PAUSE_PERMISSION, GROWTH_APPLY_REVIEW_PERMISSION, set_perm
from services.db import db
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.roles import grant_role
from test_admin_shared_growth_budget import _native

REQUESTER, REVIEWER = 831000, 831100


@pytest.fixture
def safe_provider(monkeypatch, verified_ad_policy):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-local-safe-campaign-key")
    for key, value in {
        "GROWTH_AD_EXECUTION_ENABLED": "true", "GROWTH_APPLY_ALLOW_PAUSE_RESUME": "true",
        "GROWTH_APPLY_KILL_SWITCH": "false", "GROWTH_YANDEX_CAMPAIGN_IDS": "765",
        "GROWTH_YANDEX_CLIENT_LOGIN": "test-agency", "GROWTH_YANDEX_TOKEN": "unused-fixture",
        "GROWTH_YANDEX_TOKEN_EXPIRES_AT": "2099-01-01T00:00:00+00:00", "GROWTH_YANDEX_TOKEN_SCOPE": "direct:api",
        "GROWTH_YANDEX_MAX_WEEKLY_MINOR": "100000", "GROWTH_APPLY_MAX_BUDGET_DELTA_MINOR": "20000",
        "GROWTH_APPLY_MAX_BUDGET_DELTA_PCT": "30", "GROWTH_EXECUTION_MODE": "approval_required",
    }.items():
        monkeypatch.setenv(key, value)
    for actor in (REQUESTER, REVIEWER):
        grant_role(actor, "admin")
        for permission in ("admin:growth:autopilot", GROWTH_AD_BUDGET_PERMISSION, GROWTH_AD_PAUSE_PERMISSION, GROWTH_APPLY_REVIEW_PERMISSION):
            set_perm(actor, permission, True)
        register_user_entry(actor, platform="telegram", external_user_id=str(actor))
        for platform, offset in (("vk", 1), ("max", 2)):
            token = issue_bridge_token(actor, target_platform=platform, created_from_platform="telegram", created_from_external_user_id=str(actor))
            assert register_user_entry(actor+offset, platform=platform, external_user_id=str(actor+offset), start_payload="bridge_"+token).user_id == actor
    state = {"Id":765, "Name":"Synthetic exact campaign", "Type":"UNIFIED_CAMPAIGN", "Currency":"RUB",
             "TimeZone":"Europe/Moscow", "State":"ON", "Status":"ACCEPTED", "StatusPayment":"ALLOWED",
             "UnifiedCampaign":{"BiddingStrategy":{"Search":{"BiddingStrategyType":"HIGHEST_POSITION", "HighestPosition":{"WeeklySpendLimit":500_000_000}},
             "Network":{"BiddingStrategyType":"SERVING_OFF"}}, "PackageBiddingStrategy":None,"WeeklyBudgetRollover":0}}
    calls=[]
    flags={"lost":False,"revoke":False}
    def simulate(url, *, json, **kwargs):
        assert url == "https://api.direct.yandex.com/json/v501/campaigns" and kwargs["headers"]["Client-Login"] == "test-agency"
        method, params=json["method"],json["params"]
        calls.append(method)
        if method=="get":
            assert params["SelectionCriteria"]["Ids"]==[765]
            if flags["revoke"]:
                set_perm(REQUESTER,GROWTH_AD_PAUSE_PERMISSION,False)
            result={"Campaigns":[copy.deepcopy(state)]}
        else:
            assert method in {"suspend","update"}
            if method=="suspend":
                assert params=={"SelectionCriteria":{"Ids":[765]}}
                state["State"]="SUSPENDED"
            else:
                assert state["State"]=="SUSPENDED" and params["Campaigns"][0]["Id"]==765
                state["UnifiedCampaign"].update(params["Campaigns"][0]["UnifiedCampaign"])
            if flags["lost"]:
                raise requests.Timeout("synthetic lost response")
            result={f"{method.title()}Results":[{"Id":765}]}
        return SimpleNamespace(status_code=200,json=lambda:{"result":result})
    monkeypatch.setattr(direct.requests,"post",simulate)
    return state,calls,flags


async def _route(platform, actor, command):
    if platform=="telegram":
        msg=SimpleNamespace(text=command,from_user=SimpleNamespace(id=actor),chat=SimpleNamespace(id=actor,type="private"),answer=AsyncMock(),message_id=1)
        await admin.ad_safe_campaign_cmd(msg)
        return "\n".join(c.args[0] for c in msg.answer.await_args_list)
    from runtime.messenger_ingress import _process_and_persist
    external=actor+(1 if platform=="vk" else 2)
    if platform=="vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external,"text":command}}}
        event_type="message_new"
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":command}}}
        event_type="message_created"
    event="safe-campaign-"+uuid4().hex
    extracted={"user_id":external,"external_user_id":str(external),"username":None,"display_name":None,"first_name":None,"text":command}
    ok, linked_actor, count=_process_and_persist(platform=platform,event_key=event,payload=payload,extracted=extracted,
                      normalized_text=command,event_type=event_type)
    assert ok and linked_actor==actor and count>=1
    with db() as conn:
        raw=conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,event)).fetchone()[0]
    return "\n".join(reply["text"] for reply in json.loads(raw))


def _next(text, operation):
    match=re.search(r"/adbudget "+operation+r" [A-Za-z0-9_.-]+",text)
    assert match, text
    return match.group(0)


def _rid(text):
    return int(re.search(r"Заявка #(\d+)",text).group(1))


@pytest.mark.asyncio
async def test_exact_native_emergency_pause_approval_execution_recovery_and_revocations(safe_provider,monkeypatch):
    state,calls,flags=safe_provider
    preview=await _route("telegram",REQUESTER,"/adbudget campaign-preview pause 765")
    submit=_next(preview,"campaign-submit")
    assert await _route("vk",REQUESTER,submit) != preview
    assert "другому чату" in await _route("vk",REQUESTER,submit)
    assert _native("max",REQUESTER+2,submit,group=True) is None
    assert not any(c in {"suspend","update"} for c in calls)
    local=await _route("telegram",REQUESTER,submit)
    rid=_rid(local)
    assert _rid(await _route("telegram",REQUESTER,submit))==rid
    assert "Самосогласование" in await _route("max",REQUESTER,f"/adbudget campaign-review {rid}")
    approve=_next(await _route("vk",REVIEWER,f"/adbudget campaign-review {rid}"),"campaign-confirm")
    assert "другому чату" in await _route("max",REVIEWER,approve)
    set_perm(REVIEWER,GROWTH_APPLY_REVIEW_PERMISSION,False)
    assert "Нет права" in await _route("vk",REVIEWER,approve)
    set_perm(REVIEWER,GROWTH_APPLY_REVIEW_PERMISSION,True)
    state["Name"]="Review drift"
    assert "изменилась" in (await _route("vk",REVIEWER,approve)).lower()
    state["Name"]="Synthetic exact campaign"
    assert "approved" in await _route("vk",REVIEWER,approve)
    assert "изменена" not in await _route("vk",REVIEWER,approve)
    with db() as conn:
        row=conn.execute("SELECT decision_reason FROM growth_apply_requests WHERE id=?",(rid,)).fetchone()
        assert row[0]=="native_vk_two_step_approve"
    go=_next(await _route("max",REQUESTER,f"/adbudget campaign-execute {rid}"),"campaign-go")
    set_perm(REQUESTER,GROWTH_AD_PAUSE_PERMISSION,False)
    assert "Нет права" in await _route("max",REQUESTER,go)
    set_perm(REQUESTER,GROWTH_AD_PAUSE_PERMISSION,True)
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","foreign-agency")
    assert "недоступна" in (await _route("max",REQUESTER,go)).lower()
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","test-agency")
    # A provider-observed name/scope drift invalidates exact preview before claim.
    state["Name"]="Changed synthetic name"
    assert "изменились" in (await _route("max",REQUESTER,go)).lower()
    state["Name"]="Synthetic exact campaign"
    assert calls.count("suspend")==0
    flags["lost"]=True
    result=await _route("max",REQUESTER,go)
    assert "не подтверждён" in result and "повтор запрещён" in result and calls.count("suspend")==1
    assert calls.count("update")==0 and state["State"]=="SUSPENDED"
    await _route("max",REQUESTER,go)
    assert calls.count("suspend")==1
    flags["lost"]=False
    result=await _route("vk",REQUESTER,f"/adbudget campaign-recheck {rid}")
    assert "Историческое подтверждение" in result and "Текущее состояние не проверено" in result
    assert calls.count("suspend")==1
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_requests").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_executions WHERE status='verified'").fetchone()[0]==1


@pytest.mark.asyncio
async def test_native_decrease_only_and_distinct_review_rejects_foreign_or_unsafe_request(safe_provider):
    state,calls,_=safe_provider
    state["State"]="SUSPENDED"
    assert "только снижение" in (await _route("vk",REQUESTER,"/adbudget campaign-preview decrease 765 600")).lower()
    preview=await _route("vk",REQUESTER,"/adbudget campaign-preview decrease 765 450")
    rid=_rid(await _route("vk",REQUESTER,_next(preview,"campaign-submit")))
    # Existing owner creates a different request, but the new safe native path must not admit its increase.
    unsafe=gateway.create_campaign_change(action="budget_change",campaign_id=765,actor=REQUESTER,
                                          previous_weekly_minor=50000,weekly_budget_minor=60000,submission_id="synthetic-other")
    denied=await _route("max",REVIEWER,f"/adbudget campaign-review {unsafe['id']}")
    assert "campaign-confirm" not in denied
    approve=_next(await _route("max",REVIEWER,f"/adbudget campaign-review {rid}"),"campaign-confirm")
    assert "approved" in await _route("max",REVIEWER,approve)
    go=_next(await _route("telegram",REQUESTER,f"/adbudget campaign-execute {rid}"),"campaign-go")
    assert calls.count("update")==0
    result=await _route("telegram",REQUESTER,go)
    assert "Историческое подтверждение" in result and calls.count("update")==1
    assert state["UnifiedCampaign"]["BiddingStrategy"]["Search"]["HighestPosition"]["WeeklySpendLimit"]==450_000_000
    assert state["State"]=="SUSPENDED" and calls.count("suspend")==0
    await _route("telegram",REQUESTER,go)
    assert calls.count("update")==1


@pytest.mark.asyncio
async def test_requester_revoked_after_distinct_review_during_executor_provider_read(safe_provider):
    state,calls,flags=safe_provider
    rid=_rid(await _route("telegram",REQUESTER,_next(await _route("telegram",REQUESTER,"/adbudget campaign-preview pause 765"),"campaign-submit")))
    approve=_next(await _route("vk",REVIEWER,f"/adbudget campaign-review {rid}"),"campaign-confirm")
    assert "approved" in await _route("vk",REVIEWER,approve)
    go=_next(await _route("max",REVIEWER,f"/adbudget campaign-execute {rid}"),"campaign-go")
    # This is not executor revocation: the separate current requester is revoked
    # during the exact target read, so canonical gateway must refuse dispatch.
    assert go.startswith("/adbudget campaign-go ")
    flags["revoke"]=True
    result=gateway.execute_campaign_change(request_id=rid,actor=REVIEWER)
    assert result["status"]=="blocked"
    assert state["State"]=="ON" and calls.count("suspend")==0
    assert calls.count("update")==0
    with db() as conn:
        assert conn.execute("SELECT status FROM growth_apply_executions WHERE request_id=?",(rid,)).fetchone()[0]=="blocked"
