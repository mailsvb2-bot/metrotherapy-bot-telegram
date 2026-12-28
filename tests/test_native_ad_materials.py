from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import requests

from handlers import admin
from services import growth_apply_gateway as gateway, growth_yandex_campaigns as direct
from services.admin_permissions import set_perm
from services.db import db
from services.practice_package_prices import change_price, current_price
from test_admin_shared_growth_budget import _native
from test_growth_campaign_execution import _search_keyword_rows
from test_native_safe_campaign_reduction import REQUESTER, safe_provider  # noqa: F401


async def _route(platform, command, *, actor=REQUESTER):
    if platform=="telegram":
        msg=SimpleNamespace(text=command, from_user=SimpleNamespace(id=actor),
                            chat=SimpleNamespace(id=actor,type="private"),answer=AsyncMock(),message_id=1)
        await admin.ad_materials_cmd(msg)
        return "\n".join(c.args[0] for c in msg.answer.await_args_list)
    from runtime.messenger_ingress import _process_and_persist
    external=actor+(1 if platform=="vk" else 2)
    if platform=="vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external,"text":command}}}
        event_type="message_new"
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":command}}}
        event_type="message_created"
    event="materials-"+uuid4().hex
    extracted={"user_id":external,"external_user_id":str(external),"username":None,"display_name":None,"first_name":None,"text":command}
    ok, linked_actor, count=_process_and_persist(platform=platform,event_key=event,payload=payload,extracted=extracted,
        normalized_text=command,event_type=event_type)
    assert ok and linked_actor==actor and count>=1
    with db() as conn:
        raw=conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,event)).fetchone()[0]
    return "\n".join(reply["text"] for reply in json.loads(raw))


def _historical(action, payload, evidence, *, account="test-agency"):
    """Seed an already recorded historical fixture; no provider write is simulated."""
    with db() as conn:
        key=uuid4().hex
        conn.execute("""INSERT INTO growth_apply_requests(request_key,action_type,target_platform,target_ref,payload_json,policy_json,status,requested_by,requested_at)
                     VALUES(?,?,'yandex_direct','765',?,'{}','approved',?,'2026-01-01T00:00:00+00:00')""",
                     (key,action,json.dumps(payload),REQUESTER))
        rid=conn.execute("SELECT id FROM growth_apply_requests WHERE request_key=?",(key,)).fetchone()[0]
        conn.execute("""INSERT INTO growth_apply_executions(request_id,executor_id,target_key,status,evidence_json,claimed_at,finished_at)
                     VALUES(?,?,?,'verified',?,'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')""",
                     (rid,REQUESTER,f"yandex_direct:{account}:765",json.dumps(evidence)))
    return rid


@pytest.fixture
def materials(safe_provider, monkeypatch):  # noqa: F811 - imported pytest fixture
    state, _, _=safe_provider
    state.update(State="OFF",Status="DRAFT")
    monkeypatch.setenv("GROWTH_YANDEX_CAMPAIGN_IDS","765,766,767,768,769,770,771,772,773")
    monkeypatch.setenv("GROWTH_YANDEX_LANDING_URL","https://metrotherapy.ru/listen")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE","explicit")
    monkeypatch.setenv("TELEGRAM_STARS_PRICE_PRACTICE_START_7","1500")
    responsive={"Titles":[{"Title":"Метротерапия"}],"Texts":[{"Text":"Спокойный вечер"}],
                "Href":"https://metrotherapy.ru/listen","AdImages":None,"VideoExtensions":None}
    ad={"Id":27,"CampaignId":765,"AdGroupId":25,"Status":"DRAFT","Type":"RESPONSIVE_AD","State":"OFF","ResponsiveAd":responsive}
    group={"Id":25,"CampaignId":765,"Type":"UNIFIED_AD_GROUP","RegionIds":[47],"UnifiedAdGroup":{"OfferRetargeting":"NO"}}
    phrase={"Id":56,"AdGroupId":25,"CampaignId":765,"Status":"DRAFT","Keyword":"аудио для отдыха","Bid":25_000_000}
    calls=[]
    flags={"race":False,"revoke":False,"detach":False,"timeout":False}
    def provider(url,*,json,**kwargs):
        assert url.startswith("https://api.direct.yandex.com/json/v501/")
        assert json["method"]=="get" and kwargs["headers"]["Client-Login"]=="test-agency"
        resource=url.rsplit("/",1)[-1]
        calls.append(resource)
        if flags["timeout"]:
            raise requests.Timeout("private fixture provider diagnostic")
        if resource=="campaigns":
            if flags["race"] and calls.count("campaigns")==2:
                state["Status"]=ad["Status"]="REJECTED"
            if flags["revoke"]:
                set_perm(REQUESTER,"admin:growth:autopilot",False)
            if flags["detach"]:
                with db() as conn:
                    conn.execute("UPDATE account_channel_identities SET verified_at='' WHERE platform='vk' AND external_user_id=?",(str(REQUESTER+1),))
            result={"Campaigns":[copy.deepcopy(state)]}
        elif resource=="ads":
            result={"Ads":[copy.deepcopy(ad)]}
        elif resource=="adgroups":
            result={"AdGroups":[copy.deepcopy(group)]}
        elif resource=="keywords":
            result={"Keywords":_search_keyword_rows(phrase)}
        else:
            assert resource=="audiencetargets"
            result={"AudienceTargets":[]}
        return SimpleNamespace(status_code=200,json=lambda:{"result":result})
    monkeypatch.setattr(direct.requests,"post",provider)
    candidate=direct.YandexCampaigns.from_env().moderation_candidate(765,approved_video=lambda *a:None)
    payload={**candidate["snapshot"],"ad_id":candidate["ad_id"],"weekly_budget_minor":candidate["weekly_budget_minor"],
             "intent":"direct_campaign_weekly_v2","account":"test-agency","moderation_review":"bound_v1"}
    evidence={"ad_id":27,"campaign_id":765,"moderation":"MODERATION"}
    rid=_historical("campaign_launch",payload,evidence)
    catalog=current_price("practice_start_7")
    copy_payload=gateway.preview_ad_draft_copy(region_id=47,bid_minor=2500,keyword="аудио для отдыха",title="Метротерапия",
                text="Абонемент [[price:practice_start_7:rub]]")
    _historical("ad_draft_prepare",copy_payload,{"ad_id":88,"ad_draft_ready":True})
    state["Status"]=ad["Status"]="MODERATION"
    calls.clear()
    return state,ad,phrase,calls,flags,rid,payload,evidence,catalog


@pytest.mark.asyncio
async def test_native_materials_historical_and_current_readonly_all_three(materials):
    state,ad,phrase,calls,flags,rid,payload,evidence,catalog=materials
    for platform in ("telegram","vk","max"):
        assert "/admaterials tariffs" in await _route(platform,"/admaterials")
        assert "цены актуальны" in await _route(platform,"/admaterials tariffs")
        first=await _route(platform,"/admaterials moderation")
        assert "/admaterials campaign 765" in first and "/admaterials moderation 8" in first
        assert "/admaterials campaign 773" in await _route(platform,"/admaterials moderation 8")
        history=await _route(platform,"/admaterials campaign 765")
        assert "Сохранённые ответы, не текущие статусы" in history and f"/admaterials check {rid}" in history
    for platform, external in (("vk",REQUESTER+1),("max",REQUESTER+2)):
        _, replies = _native(platform,external,"/adbudget")
        assert "/admaterials" in "\n".join(reply.text for reply in replies)
    assert not calls
    assert change_price("practice_start_7",expected=catalog,rub=catalog.rub+100,xtr=1500,changed_by=REQUESTER)
    for platform in ("telegram","vk","max"):
        report=await _route(platform,"/admaterials tariffs")
        assert "нужна сверка (текст: 1" in report and "Не проверяет текущие показы" in report
    assert not calls
    assert "Сейчас: На модерации" in await _route("telegram",f"/admaterials check {rid}")
    state["Status"]=ad["Status"]="REJECTED"
    assert "Сейчас: Отклонено" in await _route("vk",f"/admaterials check {rid}")
    state.update(Status="ACCEPTED",State="ON")
    ad.update(Status="ACCEPTED",State="ON")
    phrase["Status"]="ACCEPTED"
    accepted=await _route("max",f"/admaterials check {rid}")
    assert "Сейчас: Принято" in accepted and "не доказывает фактические показы" in accepted
    assert len(calls)==30
    with db() as conn:
        stored=conn.execute("SELECT evidence_json FROM growth_apply_executions WHERE request_id=?",(rid,)).fetchone()[0]
        history=conn.execute("SELECT details_json FROM growth_apply_audit WHERE request_id=? AND event_type='moderation_observed' ORDER BY id",(rid,)).fetchall()
    assert json.loads(stored)==evidence
    assert [json.loads(row[0])["moderation"] for row in history]==["MODERATION","REJECTED","ACCEPTED"]
    assert "Последняя запись: Принято" in await _route("telegram","/admaterials campaign 765")


@pytest.mark.asyncio
async def test_materials_scope_pagination_invalid_and_drift_never_confirms(materials, monkeypatch):
    state,ad,phrase,calls,flags,rid,payload,evidence,catalog=materials
    for i in range(9):
        _historical("campaign_launch",payload,evidence,account="foreign" if i==8 else "test-agency")
    corrupt=_historical("campaign_launch",payload,{})
    report=await _route("vk","/admaterials campaign 765")
    assert f"#{corrupt}: доказательство неполное" in report and f"/admaterials check {corrupt}" not in report
    import re
    cursor=re.search(r"/admaterials campaign 765 (\d+)",report).group(1)
    assert f"/admaterials check {rid}" in await _route("max",f"/admaterials campaign 765 {cursor}")
    for command in (f"/admaterials check {corrupt}","/admaterials campaign 999999","/admaterials moderation 3","/admaterials tariffs -1","/admaterials campaign 765 1000000000000000000"):
        assert "не подтверждена" in await _route("telegram",command)
    assert _native("vk",REQUESTER+1,"/admaterials campaign 765",group=True) is None
    assert _native("max",REQUESTER+2,"/admaterials campaign 765",group=True) is None
    assert not calls
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","foreign-cabinet")
    assert "не подтверждена" in await _route("max",f"/admaterials check {rid}")
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","test-agency")
    ad["ResponsiveAd"]["Texts"]=[{"Text":"Материал изменился"}]
    assert "не подтверждена" in await _route("vk",f"/admaterials check {rid}")
    ad["ResponsiveAd"]["Texts"]=[{"Text":"Спокойный вечер"}]
    calls.clear()
    flags["race"]=True
    assert "не подтверждена" in await _route("telegram",f"/admaterials check {rid}")
    flags["race"]=False
    state["Status"]=ad["Status"]="MODERATION"
    calls.clear()
    flags["revoke"]=True
    assert "Нет права" in await _route("max",f"/admaterials check {rid}")
    assert "Нет права" in await _route("vk","/admaterials campaign 765")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_audit WHERE event_type='moderation_observed'").fetchone()[0]==0


@pytest.mark.asyncio
async def test_materials_provider_outage_and_detached_link_never_disclose(materials):
    state,ad,phrase,calls,flags,rid,payload,evidence,catalog=materials
    flags["timeout"]=True
    result=await _route("max",f"/admaterials check {rid}")
    assert "не подтверждена" in result and "private fixture provider diagnostic" not in result
    flags["timeout"]=False
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_audit WHERE event_type='moderation_observed'").fetchone()[0]==0
    flags["detach"]=True
    # The canonical read may record a valid observation under the original
    # staff principal, but the now-detached native link receives no report.
    assert _native("vk",REQUESTER+1,f"/admaterials check {rid}") is None
    assert _native("vk",REQUESTER+1,"/admaterials campaign 765") is None
    flags["detach"]=False
    assert "Последняя запись: На модерации" in await _route("telegram","/admaterials campaign 765")
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_audit WHERE event_type='moderation_observed'").fetchone()[0]==1
        assert json.loads(conn.execute("SELECT evidence_json FROM growth_apply_executions WHERE request_id=?",(rid,)).fetchone()[0])==evidence
