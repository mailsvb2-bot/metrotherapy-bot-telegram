from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from handlers import admin, admin_visual_creatives as ui
from runtime.messenger_ingress import _process_and_persist
from services import admin_creative_planning as planning, growth_click_tracking as growth
from services.admin_ad_links import resolve_ad_link_payload
from services.admin_permissions import VISUAL_CREATIVE_PERMISSION, set_perm
from services.db import db, tx
from services.funnel_analytics import direct_entry_breakdown
from services.growth_autopilot import _verified_acquisition_snapshot
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.roles import grant_role
from test_admin_shared_growth_budget import _native
from test_growth_direct_diagnosis import _direct_receipt

ACTOR = 812750
IDEA = "Небольшая аудиопрактика в спокойном ритме."


def _message(text, actor=ACTOR, group=False):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=actor, is_bot=False),
                           chat=SimpleNamespace(type="supergroup" if group else "private", id=actor),
                           message_id=1, answer=AsyncMock())


def _native_ingress(platform, external, text, event):
    if platform == "vk":
        payload={"object":{"message":{"from_id":external,"peer_id":external,"text":text}}}
        event_type="message_new"
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"dialog"},"body":{"text":text}}}
        event_type="message_created"
    extracted={"user_id":external,"external_user_id":str(external),"username":None,"display_name":None,"first_name":None,"text":text}
    ok, actor, count = _process_and_persist(platform=platform,event_key=event,payload=payload,extracted=extracted,
                                           normalized_text=text,event_type=event_type)
    assert ok and actor==ACTOR and count>=1
    with db() as conn:
        raw = conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,event)).fetchone()[0]
    return "\n".join(row["text"] for row in json.loads(raw))


@pytest.fixture
def creative_owner(monkeypatch):
    monkeypatch.setattr(settings, "BOT_TOKEN", "test-token-for-creative-signature")
    monkeypatch.setattr(settings, "TELEGRAM_BOT_USERNAME", "metrotherapybot")
    monkeypatch.setattr(settings, "VK_GROUP_ID", "123")
    monkeypatch.setattr(settings, "MAX_BOT_LINK_BASE", "https://max.ru/metrotherapy")
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL","https://local-fixture.invalid")
    monkeypatch.setenv("VISUAL_DEPLOYMENT_COUNTRY","RU")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED","0")
    monkeypatch.setenv("VISUAL_CREATIVE_ENABLED","0")
    monkeypatch.setenv("VISUAL_CREATIVE_STUDIO_ENABLED","0")
    grant_role(ACTOR,"admin")
    for permission in (VISUAL_CREATIVE_PERMISSION,"admin:adlinks","admin:growth:autopilot"):
        set_perm(ACTOR,permission,True)
    register_user_entry(ACTOR,platform="telegram",external_user_id=str(ACTOR))
    for channel,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
        bridge=issue_bridge_token(ACTOR,target_platform=channel,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
        assert register_user_entry(uid,platform=channel,external_user_id=str(uid),start_payload="bridge_"+bridge).user_id==ACTOR
    # Guard accidental paid generation or provider mutation across all routes.
    monkeypatch.setattr(ui,"submit_metrotherapy_studio_variant",lambda *a,**k:pytest.fail("paid creative"))
    monkeypatch.setattr(ui,"create_metrotherapy_visual",lambda *a,**k:pytest.fail("paid generation"))
    from services import growth_apply_gateway
    monkeypatch.setattr(growth_apply_gateway,"create_campaign_change",lambda *a,**k:pytest.fail("provider change"))
    return ACTOR


@pytest.mark.asyncio
async def test_real_studio_link_routes_to_direct_and_chooser_consent_and_same_reports(creative_owner, monkeypatch):
    command="/creative_concepts image "+IDEA
    tg=_message(command)
    await ui.creative_concepts(tg)
    text=tg.answer.await_args.args[0]
    variants=re.findall(r"mtv_[a-f0-9]{20}",text)
    assert len(variants)==3 and len(set(variants))==3
    experiment=re.search(r"mtexp_[a-f0-9]{20}",text).group(0)
    for channel,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
        native=_native_ingress(channel,uid,command,"studio-preview-"+channel)
        assert all(v in native for v in variants) and experiment in native
        assert _native(channel,uid,command,group=True) is None
    outputs=[]
    for channel,uid,variant,source,destination in (
        ("telegram",ACTOR,variants[0],"vk_post","telegram"),
        ("vk",ACTOR+101,variants[1],"organic","vk"),
        ("max",ACTOR+102,variants[2],"max_post","max"),
        ("max",ACTOR+102,variants[2],"organic","site"),
    ):
        link_command=f"/creative_link image {variant} {source} {destination} {IDEA}"
        if channel=="telegram":
            msg=_message(link_command)
            await ui.creative_link(msg)
            reply=msg.answer.await_args.args[0]
        else:
            reply=_native_ingress(channel,uid,link_command,"studio-link-"+destination)
        link_id=int(re.search(r"ссылка #(\d+)",reply).group(1))
        assert variant in reply and experiment in reply and "не подтверждены" in reply
        payload=f"ad_{link_id}"
        exact=resolve_ad_link_payload(payload)
        assert exact["experiment_id"]==exact["campaign"]==experiment
        assert exact["variant_id"]==exact["creative"]==variant
        assert exact.get("campaign_id") is None and exact.get("creative_id") is None
        assert exact.get("destination_messenger")== (destination if destination!="site" else None)
        assert exact["ad_placement"] == {"vk_post":"vk","organic":"unknown","max_post":"max"}[source]
        assert ("acq_"+payload in reply) if destination!="site" else ("/pay/r/"+payload in reply)
        outputs.append((destination,link_id,variant,payload))
        # Retry from another verified private staff route resolves the exact
        # same local link without a second row.
        _,repeat=_native("vk",ACTOR+101,link_command)
        assert "ссылка #"+str(link_id) in repeat[0].text
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==4
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_requests").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox").fetchone()[0]==0
    now=datetime.now(timezone.utc).replace(microsecond=0)
    for index,(destination,link_id,variant,payload) in enumerate(outputs[:3]):
        buyer=_direct_receipt({"payload":payload},destination,ACTOR+200+index,now-timedelta(hours=48),demo_age=1)
        with db() as conn:
            meta=json.loads(conn.execute("SELECT meta FROM events WHERE user_id=? AND name='growth_direct_consent'",(buyer,)).fetchone()[0])
        assert meta["variant_id"]==variant and meta["experiment_id"]==experiment
        assert meta["registered_link_id"]==str(link_id)
    destination,site_id,site_variant,site_payload=outputs[3]
    assert destination=="site"
    native_buyer=ACTOR+210
    buyer=register_user_entry(native_buyer,platform="max",external_user_id=str(native_buyer)).user_id
    # Exercise the real site chooser HTTP handler, not a direct ticket call.
    from urllib.parse import parse_qs, urlparse
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer
    from runtime import messenger_webhooks
    app=web.Application()
    messenger_webhooks._register_growth_routes(app)
    path=f"/pay/r/{site_payload}/max"
    async with TestClient(TestServer(app)) as client:
        declined=await client.get(path,allow_redirects=False)
        assert declined.status==302 and parse_qs(urlparse(declined.headers["Location"]).query)["start"]==["acq_none"]
        with db() as conn:
            assert conn.execute("SELECT COUNT(*) FROM events WHERE name='messenger_choice'").fetchone()[0]==0
        reply=await client.post(path,headers={"Origin":"https://local-fixture.invalid"},
                                data={"measurement":"allow"},allow_redirects=False)
        assert reply.status==303
        ticket=parse_qs(urlparse(reply.headers["Location"]).query)["start"][0]
        assert growth.is_measurement_ticket(ticket)
    assert growth.redeem_measurement_ticket(buyer,platform="max",token=ticket)
    with db() as conn,tx(conn):
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? OR name IN ('ad_click_redirect','messenger_choice')",
                     ((now-timedelta(hours=48)).isoformat(),buyer))
    run_event_conversion_bridge_once()
    direct=direct_entry_breakdown(now=now)["maturity"]
    assert direct["complete"] and direct["mature_starts"]==3
    assert {(item["registered_link_id"],item["creative"]) for item in direct["items"]}=={(str(r[1]),r[2]) for r in outputs[:3]}
    chooser=_verified_acquisition_snapshot("all",horizon_hours=24)
    assert chooser["complete"] and chooser["choices"]==chooser["starts"]==1
    row,=chooser["items"]
    assert row["registered_link_id"]==str(site_id) and row["creative"]==site_variant
    for report in ("creative-review","direct-review"):
        text=f"/adfunding {report} all 24 0"
        expected = site_variant if report=="creative-review" else variants[0]
        message=_message(text)
        await admin.ad_funding_cmd(message)
        assert expected in message.answer.await_args.args[0]
        for platform,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
            _,reply=_native(platform,uid,text)
            assert expected in reply[0].text
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0]==0
    # A tampered Studio variant in one receipt cannot remain a valid local cohort.
    with db() as conn,tx(conn):
        row=conn.execute("SELECT id,meta FROM events WHERE name='messenger_choice'").fetchone()
        meta=json.loads(row["meta"]);meta["variant_id"]=variants[0]
        conn.execute("UPDATE events SET meta=? WHERE id=?",(json.dumps(meta),row["id"]))
    assert not _verified_acquisition_snapshot("all",horizon_hours=24)["complete"]


@pytest.mark.asyncio
async def test_studio_stale_price_brand_foreign_role_and_disabled_destination(creative_owner,monkeypatch):
    from services.practice_package_prices import current_price, change_price
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE","explicit")
    concept=IDEA+" Пакет [[price:practice_start_7:rub]]."
    before=planning.execute_local_creative_command(ACTOR,"/creative_concepts image "+concept)
    variant=re.search(r"mtv_[a-f0-9]{20}",before).group(0)
    link=f"/creative_link image {variant} organic telegram {concept}"
    current=current_price("practice_start_7")
    assert change_price("practice_start_7",expected=current,rub=current.rub+1,xtr=current.xtr,changed_by=ACTOR)
    assert "изменился" in planning.execute_local_creative_command(ACTOR,link)
    after=planning.execute_local_creative_command(ACTOR,"/creative_concepts image "+concept)
    variant2=re.search(r"mtv_[a-f0-9]{20}",after).group(0)
    assert variant!=variant2
    link2=link.replace(variant,variant2)
    monkeypatch.setenv("METRO_CREATIVE_PRIMARY_COLOR","#123456")
    assert "изменился" in planning.execute_local_creative_command(ACTOR,link2)
    monkeypatch.delenv("METRO_CREATIVE_PRIMARY_COLOR")
    assert "изменился" in planning.execute_local_creative_command(ACTOR,link2.replace(concept,"Другая идея."))
    assert "ID_ВАРИАНТА" in planning.execute_local_creative_command(ACTOR,link2.replace("organic","yandex_direct"))
    # Unlinked native IDs and unauthorized ordinary principals cannot create.
    assert _native("vk",ACTOR+999,link2) is None
    assert planning.execute_local_creative_command(ACTOR+999,link2)=="Недоступно."
    set_perm(ACTOR,"admin:adlinks",False)
    _,denied=_native("max",ACTOR+102,link2)
    assert denied[0].text=="Недоступно."
    set_perm(ACTOR,"admin:adlinks",True)
    set_perm(ACTOR,VISUAL_CREATIVE_PERMISSION,False)
    assert planning.execute_local_creative_command(ACTOR,link2)=="Недоступно."
    set_perm(ACTOR,VISUAL_CREATIVE_PERMISSION,True)
    monkeypatch.setenv("GROWTH_CLICK_BASE_URL","http://local-fixture.invalid")
    assert "HTTPS" in planning.execute_local_creative_command(ACTOR,link2.replace("telegram ","site "))
    group=_message(link2,group=True)
    await ui.creative_link(group)
    group.answer.assert_not_awaited()
    # Actual role revocation after preview/preliminary checks but before the
    # existing DB owner's transaction must not create even a local link.
    from services import admin_ad_links
    original = admin_ad_links.create_ad_link
    def revoked_before_transaction(*args, **kwargs):
        set_perm(ACTOR,"admin:adlinks",False)
        return original(*args, **kwargs)
    monkeypatch.setattr(admin_ad_links,"create_ad_link",revoked_before_transaction)
    assert planning.execute_local_creative_command(ACTOR,link2)=="Недоступно."
    monkeypatch.setattr(admin_ad_links,"create_ad_link",original)
    set_perm(ACTOR,"admin:adlinks",True)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==0


def test_existing_link_owner_rolls_back_on_failed_final_authorization(creative_owner):
    from services.admin_ad_links import create_ad_link

    checks=[]
    def authorize():
        checks.append(True)
        if len(checks)==2:
            raise PermissionError("revoked")
    dimensions={"experiment_id":"mtexp_"+"a"*20,"variant_id":"mtv_"+"b"*20,"destination_messenger":"telegram"}
    args={"source":"organic","campaign":dimensions["experiment_id"],"creative":dimensions["variant_id"],
          "dimensions":dimensions,"request_digest":"a"*64}
    with pytest.raises(PermissionError):
        create_ad_link(**args,authorize=authorize)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==0
    first=create_ad_link(**args)
    assert create_ad_link(**args)["id"]==first["id"]
    with pytest.raises(ValueError,match="Conflicting"):
        create_ad_link(**{**args,"creative":"forged"})
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==1


def test_native_creative_uses_verified_scoped_marketing_role_not_generic_identity(creative_owner):
    from services.roles import revoke_role
    actor=ACTOR+500
    external=ACTOR+501
    register_user_entry(actor,platform="telegram",external_user_id=str(actor))
    bridge=issue_bridge_token(actor,target_platform="vk",created_from_platform="telegram",created_from_external_user_id=str(actor))
    assert register_user_entry(external,platform="vk",external_user_id=str(external),start_payload="bridge_"+bridge).user_id==actor
    command="/creative_concepts image "+IDEA
    _,denied=_native("vk",external,command)
    assert denied[0].text=="Недоступно."
    grant_role(actor,"marketing")
    set_perm(actor,VISUAL_CREATIVE_PERMISSION,True)
    set_perm(actor,"admin:adlinks",False)
    _,preview=_native("vk",external,command)
    variant=re.search(r"mtv_[a-f0-9]{20}",preview[0].text).group(0)
    link=f"/creative_link image {variant} organic vk {IDEA}"
    _,denied=_native("vk",external,link)
    assert denied[0].text=="Недоступно."
    set_perm(actor,"admin:adlinks",True)
    _,created=_native("vk",external,link)
    assert "ссылка #" in created[0].text
    revoke_role(actor,"marketing")
    _,denied=_native("vk",external,link)
    assert denied[0].text=="Недоступно."
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==1


def test_studio_registration_expected_local_outage_not_unexpected_runtime_fault(creative_owner, monkeypatch):
    import sqlite3
    from services import admin_ad_links

    preview=planning.execute_local_creative_command(ACTOR,"/creative_concepts image "+IDEA)
    variant=re.search(r"mtv_[a-f0-9]{20}",preview).group(0)
    command=f"/creative_link image {variant} organic telegram {IDEA}"
    for expected in (sqlite3.OperationalError("private database detail"),
                     admin_ad_links.AdLinkRegistrationUnavailable("private schema detail")):
        def unavailable(*a, **k):
            raise expected
        monkeypatch.setattr(admin_ad_links,"create_ad_link",unavailable)
        assert planning.execute_local_creative_command(ACTOR,command)=="Данные недоступны, никаких изменений."
    # Programming faults must remain visible to the existing native/runtime
    # error boundary, never presented as a successful local registration.
    def unexpected(*a, **k):
        raise RuntimeError("synthetic programming fault")
    monkeypatch.setattr(admin_ad_links,"create_ad_link",unexpected)
    with pytest.raises(RuntimeError,match="synthetic programming fault"):
        planning.execute_local_creative_command(ACTOR,command)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM admin_ad_links").fetchone()[0]==0
