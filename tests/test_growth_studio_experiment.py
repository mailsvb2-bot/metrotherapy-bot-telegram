from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from handlers import admin
from services import admin_creative_planning as planning, growth_click_tracking as growth
from services.admin_ad_links import create_ad_link, read_studio_experiment_inventory
from services.db import db,tx
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_runtime_report import build_studio_experiment_report
from services.messenger.entrypoints import register_user_entry
from test_admin_creative_planning import ACTOR, IDEA, _message, _native_ingress, creative_owner  # noqa:F401
from test_admin_shared_growth_budget import _native
from test_growth_direct_diagnosis import _direct_receipt


def _links():
    preview=planning.execute_local_creative_command(ACTOR,"/creative_concepts image "+IDEA)
    experiment=re.search(r"mtexp_[a-f0-9]{20}",preview).group(0)
    variants=re.findall(r"mtv_[a-f0-9]{20}",preview)
    options=((variants[0],"organic","telegram"),(variants[1],"organic","vk"),
             (variants[1],"organic","site"),(variants[2],"max_post","max"),
             (variants[2],"partner","telegram"))
    links=[]
    for variant,source,destination in options:
        result=planning.create_studio_variant_link(ACTOR,f"image {variant} {source} {destination} {IDEA}")
        links.append({**result,"payload":f"ad_{result['link_id']}"})
    return experiment,variants,links


def _stars_purchase(buyer, charge, started, offset, monkeypatch):
    from services import growth_conversion_hub
    from services.payments import telegram_stars as stars
    with monkeypatch.context() as m:
        invoice=started+timedelta(hours=1)
        m.setattr(growth_conversion_hub,"_utc_now",lambda:invoice)
        m.setattr("services.events._now_utc_iso",lambda:invoice.isoformat())
        payload=stars.build_stars_payload(buyer_user_id=buyer,package_id="practice_start_7",unique_invoice=True)
        order=stars.parse_stars_payload(payload)
        stars.reserve_invoice_measurement(order)
        m.setattr(stars,"_utc_iso",lambda:(started+timedelta(hours=offset)).isoformat())
        args=dict(user_id=buyer,payload=payload,total_amount=order.amount_xtr,currency="XTR",telegram_charge_id=charge)
        assert stars.record_successful_stars_payment(**args).completed
        assert stars.record_successful_stars_payment(**args).duplicate
    return order.amount_xtr


def _rub_purchase(buyer, payment, started, source):
    from services.payments.yookassa_quotes import CheckoutQuote, bind_checkout_payment, reserve_checkout_quote
    from growth_payment_fixture import fulfill_bound_quote
    quote=CheckoutQuote("quote-"+payment,buyer,"practice_start_7",12300,"RUB",source,"")
    assert reserve_checkout_quote(quote)
    provider={"id":payment,"amount":{"value":"123.00","currency":"RUB"},
              "metadata":{"intent_id":quote.intent_id,"user_id":str(buyer),"external_user_id":str(buyer),
                          "kind":"tokens","source":source,"package_id":quote.package_id,"quote_version":"1"}}
    assert bind_checkout_payment(quote,provider)
    with db() as conn,tx(conn):
        conn.execute("UPDATE yookassa_checkout_quotes SET created_at=? WHERE intent_id=?",
                     ((started+timedelta(hours=1)).isoformat(),quote.intent_id))
    assert fulfill_bound_quote(quote,payment,completed_at=started+timedelta(hours=10)).inserted
    assert not fulfill_bound_quote(quote,payment,completed_at=started+timedelta(hours=10)).inserted


def _review(experiment,horizon=24):
    output=[]
    for page in range(10):
        text=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",horizon,page))
        output.append(text)
        if "Далее:" not in text:
            return "\n".join(output)
    pytest.fail("unbounded experiment report")


@pytest.mark.asyncio
async def test_exact_studio_receipts_purchases_refunds_and_admin_three_channels(creative_owner,monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestClient,TestServer
    from urllib.parse import parse_qs,urlparse
    from runtime import messenger_webhooks
    from services.payments.telegram_stars_refunds import prepare_stars_refund,claim_stars_refund_attempt,mark_stars_refund_provider_succeeded,complete_stars_refund
    from services.payments.yookassa_refunds import record_yookassa_refund

    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED","1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE","explicit")
    experiment,variants,links=_links()
    scope,inventory=read_studio_experiment_inventory(experiment)
    assert len(inventory)==5 and set(scope.payloads)=={link["payload"] for link in links}
    report_now=datetime.now(timezone.utc).replace(microsecond=0)+timedelta(minutes=1)
    monkeypatch.setattr("services.growth_autopilot._utc_now",lambda:report_now)
    start=report_now-timedelta(hours=192)
    tg=_direct_receipt(links[0],"telegram",ACTOR+1000,start)
    first=_stars_purchase(tg,"experiment-stars-refunded",start,2,monkeypatch)
    second=_stars_purchase(tg,"experiment-stars-later",start,26,monkeypatch)
    prepared = prepare_stars_refund("experiment-stars-refunded",requested_by=ACTOR)
    claimed = claim_stars_refund_attempt("experiment-stars-refunded", attempt=prepared.attempt)
    mark_stars_refund_provider_succeeded("experiment-stars-refunded", attempt=claimed.attempt)
    complete_stars_refund("experiment-stars-refunded")
    _direct_receipt(links[1],"vk",ACTOR+1001,start)
    _direct_receipt(links[3],"max",ACTOR+1002,report_now-timedelta(hours=5))

    # Actual localhost site chooser consent; default GET yields no ticket.
    max_native=ACTOR+1003
    buyer=register_user_entry(max_native,platform="max",external_user_id=str(max_native)).user_id
    app=web.Application()
    messenger_webhooks._register_growth_routes(app)
    path=f"/pay/r/{links[2]['payload']}/max"
    async with TestClient(TestServer(app)) as client:
        denied=await client.get(path,allow_redirects=False)
        assert denied.status==302 and parse_qs(urlparse(denied.headers["Location"]).query)["start"]==["acq_none"]
        accepted=await client.post(path,headers={"Origin":"https://local-fixture.invalid"},
                                   data={"measurement":"allow"},allow_redirects=False)
        assert accepted.status==303
        receipt=parse_qs(urlparse(accepted.headers["Location"]).query)["start"][0]
    assert growth.redeem_measurement_ticket(buyer,platform="max",token=receipt)
    # Same-account retry is an idempotent acknowledgement, not a second start.
    assert growth.redeem_measurement_ticket(buyer,platform="max",token=receipt)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='funnel_start_command'",(buyer,)).fetchone()[0]==1
    with db() as conn,tx(conn):
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? OR name IN ('ad_click_redirect','messenger_choice')",
                     (start.isoformat(),buyer))
    _rub_purchase(buyer,"experiment-rub",start,"max")
    refunded=record_yookassa_refund({"event":"refund.succeeded","object":{"id":"experiment-rub-refund",
        "status":"succeeded","payment_id":"experiment-rub","amount":{"value":"23.00","currency":"RUB"}}})
    assert refunded.ok
    assert record_yookassa_refund({"event":"refund.succeeded","object":{"id":"experiment-rub-refund",
        "status":"succeeded","payment_id":"experiment-rub","amount":{"value":"23.00","currency":"RUB"}}}).ok

    # Legacy organic using identical labels cannot masquerade as an exact Studio link.
    ordinary=create_ad_link("organic",campaign=experiment,creative=variants[0])
    _direct_receipt(ordinary,"telegram",ACTOR+1004,start)
    assert len(read_studio_experiment_inventory(experiment)[1])==5
    run_event_conversion_bridge_once(batch_size=500)
    first_window=_review(experiment)
    assert "Доказательства неполны" not in first_window
    assert "RUB: подтверждённых покупок 1; валовые 123.00 ₽; чистые 100.00 ₽" in first_window
    assert f"XTR: подтверждённых покупок 1; валовые {first} XTR; чистые 0 XTR" in first_window
    assert "незрелых: 1" in first_window and "Нет зрелых согласованных переходов" in first_window
    assert "нет подтверждённых покупок; сумма не подтверждена" in first_window
    assert "не подтверждены" in first_window and "нет причинного победителя".lower() in first_window.lower()
    assert f"ссылка #{ordinary['id']} ·" not in first_window
    assert all(v in first_window for v in variants)
    assert "experiment-rub" not in first_window and "experiment-stars" not in first_window and str(buyer) not in first_window
    long_window=_review(experiment,168)
    assert f"XTR: подтверждённых покупок 2; валовые {first+second} XTR; чистые {second} XTR" in long_window

    command=f"/adfunding experiment {experiment} all 24 0"
    msg=_message(command)
    await admin.ad_funding_cmd(msg)
    expected=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0))
    assert "\n".join(call.args[0] for call in msg.answer.await_args_list)==expected
    for channel,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
        text=_native_ingress(channel,uid,command,"experiment-report-"+channel)
        assert text==expected and _native(channel,uid,command,group=True) is None
    # The previously isolated experiment report now reaches existing digest-bound
    # GrowthAutopilot cards through each real private native admin adapter.
    inbox_command=f"/adfunding experiment-actions {experiment} all 24 0"
    inbox=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0),action_view=True)
    assert "studio_observe_more" in inbox and "GUARDED_AUTO недоступен" in inbox
    assert "studio_cost_verification_required" not in inbox
    cards=re.findall(r"/adfunding experiment-action mtexp_[a-f0-9]{20} all 24 ga:h[a-f0-9]{16}",inbox)
    assert cards and len(set(cards))==len(cards)
    # Full private Telegram handler plus VK/MAX persistent ingress/outbox, no provider calls.
    for i,command in enumerate((inbox_command,cards[0])):
        message=_message(command)
        await admin.ad_funding_cmd(message)
        actual="\n".join(call.args[0] for call in message.answer.await_args_list)
        if i==0:
            assert actual==inbox
        else:
            assert "autopilot_can_apply_now=False" in actual and "Точный расход неизвестен" in actual
            assert variants[0] in actual or variants[1] in actual or variants[2] in actual
        for channel,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
            assert _native_ingress(channel,uid,command,f"experiment-autopilot-{channel}-{i}")==actual
            assert _native(channel,uid,command,group=True) is None
    assert _native("vk",ACTOR+999,inbox_command) is None
    group_message=_message(inbox_command,group=True)
    await admin.ad_funding_cmd(group_message)
    assert not group_message.answer.await_count
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_requests").fetchone()[0]==0

    # Tampered registered variant is not a label-matching winner; evidence fails closed.
    with db() as conn,tx(conn):
        row=conn.execute("SELECT id,meta FROM events WHERE name='messenger_choice'").fetchone()
        original=row["meta"]; meta=json.loads(original);meta["variant_id"]=variants[0]
        conn.execute("UPDATE events SET meta=? WHERE id=?",(json.dumps(meta),row["id"]))
    broken=_review(experiment)
    assert "Доказательства неполны" in broken and "123.00 ₽" not in broken
    blocked=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0),action_view=True)
    assert "Доказательства неполны" in blocked and "ga:h" not in blocked
    with db() as conn,tx(conn):
        conn.execute("UPDATE events SET meta=? WHERE id=?",(original,row["id"]))
    # Consent withdrawal removes ad linkage, not the canonical money/refund ledger.
    growth.withdraw_local_measurement(buyer,platform="max")
    after=_review(experiment)
    assert "123.00 ₽" not in after and f"{first} XTR" in after
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM payments WHERE provider_charge_id='experiment-rub'").fetchone()[0]==1
        assert conn.execute("SELECT COUNT(*) FROM yookassa_refunds WHERE payment_id='experiment-rub'").fetchone()[0]==1


def test_studio_scope_unknown_refund_wrong_registration_and_read_permission(creative_owner,monkeypatch):
    from services.admin_permissions import set_perm
    experiment,variants,links=_links()
    now=datetime.now(timezone.utc).replace(microsecond=0)+timedelta(minutes=1)
    monkeypatch.setattr("services.growth_autopilot._utc_now",lambda:now)
    start=now-timedelta(hours=48)
    user=_direct_receipt(links[0],"telegram",ACTOR+1020,start)
    _rub_purchase(user,"experiment-ambiguous-refund",start,"telegram")
    run_event_conversion_bridge_once(batch_size=500)
    # Canonical ledger explicitly marks an unresolved refund: gross remains
    # proven, but net must not be manufactured as if the refund were zero.
    with db() as conn,tx(conn):
        conn.execute("UPDATE payments SET processing_status='refund_action_required' WHERE provider_charge_id='experiment-ambiguous-refund'")
    report=_review(experiment)
    assert "валовые 123.00 ₽; чистые не подтверждено" in report
    inbox=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0),action_view=True)
    assert "studio_refund_review" in inbox and "studio_cost_verification_required" not in inbox
    command=f"/adfunding experiment-actions {experiment} all 24 0"
    _,native=_native("max",ACTOR+102,command)
    assert "studio_refund_review" in "\n".join(reply.text for reply in native)
    registered_id=links[0]["link_id"]
    with db() as conn,tx(conn):
        stored=conn.execute("SELECT request_digest FROM admin_ad_links WHERE id=?",(registered_id,)).fetchone()[0]
        conn.execute("UPDATE admin_ad_links SET request_digest=? WHERE id=?",("b"*64,registered_id))
    with pytest.raises(ValueError,match="Регистрация"):
        build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0))
    with db() as conn,tx(conn):
        conn.execute("UPDATE admin_ad_links SET request_digest=? WHERE id=?",(stored,registered_id))
    with pytest.raises(ValueError):
        build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",168,2000))
    assert "нет подтверждённых регистраций" in _review("mtexp_"+"0"*20).lower()
    set_perm(ACTOR,"admin:adlinks",False)
    with pytest.raises(PermissionError):
        build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0))
    _,denied=_native("max",ACTOR+102,f"/adfunding experiment {experiment} all 24 0")
    assert "123.00 ₽" not in denied[0].text
    _,denied=_native("max",ACTOR+102,command)
    assert "studio_refund_review" not in denied[0].text and "Нет права" in denied[0].text


def test_studio_comparison_requires_exact_same_segment_mature_sample(creative_owner,monkeypatch):
    preview=planning.execute_local_creative_command(ACTOR,"/creative_concepts image "+IDEA)
    experiment=re.search(r"mtexp_[a-f0-9]{20}",preview).group(0)
    variants=re.findall(r"mtv_[a-f0-9]{20}",preview)
    links=[planning.create_studio_variant_link(ACTOR,f"image {variant} organic telegram {IDEA}")
           for variant in variants[:2]]
    now=datetime.now(timezone.utc).replace(microsecond=0)+timedelta(minutes=1)
    monkeypatch.setattr("services.growth_autopilot._utc_now",lambda:now)
    start=now-timedelta(hours=48)
    first_buyer=None
    for index,link in enumerate(links):
        for offset in range(20):
            buyer=_direct_receipt({"payload":f"ad_{link['link_id']}"},"telegram",ACTOR+1100+index*100+offset,start)
            if index==offset==0:
                first_buyer=buyer
    assert first_buyer is not None
    _rub_purchase(first_buyer,"experiment-same-segment",start,"telegram")
    run_event_conversion_bridge_once(batch_size=500)
    text=_review(experiment)
    assert text.count("Наблюдаемая доля оплаченных входов")==2
    assert "5.0%" in text or "5,0%" in text or "5%" in text
    assert "Нет причинного победителя" in text
    assert "валовые 123.00 ₽; чистые 123.00 ₽" in text
    assert "в наблюдаемой выборке нет подтверждённых покупок" in text
    parameters=(experiment,"all",24,0)
    inbox=build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True)
    assert "studio_cost_verification_required" in inbox and "studio_observe_more" not in inbox
    card_id=re.search(r"ga:h[a-f0-9]{16}",inbox).group(0)
    preview=build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True,card_id=card_id)
    assert "studio_cost_verification_required" in preview and "autopilot_can_apply_now=False" in preview
    assert "Точный расход неизвестен" in preview and "оптимизация заблокирована" in preview.lower()
    assert all(variant in preview for variant in variants[:2]) and all(f"#{link['link_id']}" in preview for link in links)
    assert preview==build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True,card_id=card_id)
    # An independently authorized admin cannot use another admin's exact digest.
    from services.roles import grant_role
    from services.admin_permissions import set_perm
    from services.admin_creative_planning import VISUAL_CREATIVE_PERMISSION
    foreign_actor=ACTOR+8000
    grant_role(foreign_actor,"admin")
    for permission in (VISUAL_CREATIVE_PERMISSION,"admin:adlinks","admin:growth:autopilot"):
        set_perm(foreign_actor,permission,True)
    assert "studio_cost_verification_required" in build_studio_experiment_report(staff_id=foreign_actor,parameters=parameters,action_view=True)
    assert "устарела" in build_studio_experiment_report(staff_id=foreign_actor,parameters=parameters,action_view=True,card_id=card_id)
    from services.admin_growth_funding_intent import funding_experiment_action_parameters
    for token in ("ga:1", "ga:1:studio_cost_verification_required", "0", "ga:h"+"b"*17):
        assert funding_experiment_action_parameters(f"/adfunding experiment-action {experiment} all 24 {token}") is None
        with pytest.raises(ValueError):
            build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True,card_id=token)
    assert funding_experiment_action_parameters(f"/adfunding experiment-actions {experiment} all 24 2000") is None
    assert funding_experiment_action_parameters(f"/adfunding experiment-actions {experiment} all 24 {card_id}") is None
    with pytest.raises(ValueError):
        build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,1),action_view=True)
    # Foreign evidence scope: exact same button cannot open a different horizon or experiment.
    for foreign in ((experiment,"all",168,0),("mtexp_"+"0"*20,"all",24,0)):
        assert "устарела" in build_studio_experiment_report(staff_id=ACTOR,parameters=foreign,action_view=True,card_id=card_id)
    growth.withdraw_local_measurement(first_buyer,platform="telegram")
    assert "устарела" in build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True,card_id=card_id)
    fresh=build_studio_experiment_report(staff_id=ACTOR,parameters=parameters,action_view=True)
    assert "studio_observe_more" in fresh and "studio_cost_verification_required" not in fresh
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_apply_requests").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0]==0
    # A registration with ambiguous duplicate JSON keys cannot be accepted
    # just because the last key matches the selected exact variant.
    with db() as conn,tx(conn):
        row=conn.execute("SELECT dimensions_json FROM admin_ad_links WHERE id=?",(links[0]["link_id"],)).fetchone()
        malformed='{"variant_id":"mtv_'+"0"*20+'",'+row["dimensions_json"][1:]
        conn.execute("UPDATE admin_ad_links SET dimensions_json=? WHERE id=?",(malformed,links[0]["link_id"]))
    with pytest.raises(ValueError,match="Регистрац"):
        build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0))


@pytest.mark.asyncio
async def test_owner_recommendation_mode_is_shared_private_versioned_and_never_enables_spend(creative_owner, monkeypatch):
    from services import growth_autopilot, growth_autopilot_policy as policy
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,True)

    experiment,_,_=_links()
    assert policy.read_policy()=={"available":True,"mode":"RECOMMEND","version":0}
    command="/adfunding autopilot-mode off 0"
    msg=_message(command)
    msg.from_user.is_bot=False
    await admin.ad_funding_cmd(msg)
    assert "OFF" in msg.answer.await_args.args[0]
    assert policy.read_policy()["mode"]=="OFF"
    assert policy.read_policy()["version"]==1
    for channel,uid in (("vk",ACTOR+101),("max",ACTOR+102)):
        text=_native_ingress(channel,uid,"/adfunding autopilot-mode","local-mode-"+channel)
        assert "OFF" in text and "Версия: 1" in text
        assert _native(channel,uid,command,group=True) is None
    blocked=build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0),action_view=True)
    assert "Рекомендации выключены" in blocked
    snapshot=growth_autopilot.build_growth_autopilot_snapshot("all")
    assert snapshot["recommendations"]==[] and snapshot["data_quality"]["external_writes_enabled"] is False
    with monkeypatch.context() as m:
        m.setattr(growth_autopilot,"build_growth_autopilot_snapshot",lambda *a,**k: pytest.fail("OFF cycle reads report"))
        assert growth_autopilot.run_growth_cycle()["recommendation_kinds"]==[]
    stale=_native_ingress("vk",ACTOR+101,"/adfunding autopilot-mode recommend 0","local-mode-stale")
    assert policy.read_policy()["version"]==1
    assert policy.read_policy()["mode"]=="OFF"
    _native_ingress("max",ACTOR+102,"/adfunding autopilot-mode analytics 1","local-mode-analytics")
    assert policy.read_policy()=={"available":True,"mode":"ANALYTICS","version":2}
    assert growth_autopilot.build_growth_autopilot_snapshot("all")["recommendations"]==[]
    assert "Рекомендации выключены" in build_studio_experiment_report(staff_id=ACTOR,parameters=(experiment,"all",24,0),action_view=True)
    _native_ingress("vk",ACTOR+101,"/adfunding autopilot-mode guarded_auto 2","local-mode-impossible")
    assert policy.read_policy()["version"]==2
    _native_ingress("vk",ACTOR+101,"/adfunding autopilot-mode recommend 2","local-mode-recommend")
    assert policy.read_policy()=={"available":True,"mode":"RECOMMEND","version":3}
    assert growth_autopilot.build_growth_autopilot_snapshot("all")["recommendations"]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0]==0


def test_recommendation_policy_compare_and_swap_corrupt_state_and_revocation(creative_owner, monkeypatch):
    from services import growth_autopilot_policy as policy
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,True)
    with pytest.raises(ValueError):
        policy.change_policy(ACTOR,mode="GUARDED_AUTO",expected_version=0)
    assert policy.change_policy(ACTOR,mode="ANALYTICS",expected_version=0)["version"]==1
    assert policy.change_policy(ACTOR,mode="ANALYTICS",expected_version=1)["version"]==1
    with pytest.raises(ValueError,match="stale"):
        policy.change_policy(ACTOR,mode="RECOMMEND",expected_version=0)
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
    with pytest.raises(PermissionError):
        policy.change_policy(ACTOR,mode="RECOMMEND",expected_version=1)
    assert policy.read_policy()["mode"]=="ANALYTICS"
    with db() as conn, tx(conn):
        conn.execute("UPDATE engine_state SET value=? WHERE key=?", ('{"mode":"RECOMMEND","version":1,"history":[{}]}',policy._KEY))
    assert policy.read_policy()=={"available":False,"mode":"OFF","version":None}
    assert not policy.recommendations_allowed(policy.read_policy())


def test_recommendation_mode_change_during_snapshot_invalidates_cards(creative_owner, monkeypatch):
    from services import growth_autopilot, growth_autopilot_policy as policy
    from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,True)
    original=growth_autopilot._event_counts
    def changed(period, **kwargs):
        policy.change_policy(ACTOR,mode="OFF",expected_version=0)
        return original(period, **kwargs)
    monkeypatch.setattr(growth_autopilot,"_event_counts",changed)
    snapshot=growth_autopilot.build_growth_autopilot_snapshot("today")
    assert snapshot["recommendation_policy"]["mode"]=="OFF"
    assert snapshot["recommendations"]==[]


def test_recommendation_policy_read_fails_closed_at_storage_and_decode_boundaries(creative_owner, monkeypatch):
    import sqlite3
    from psycopg import OperationalError as PgOperationalError
    from services import growth_autopilot_policy as policy

    unavailable = {"available": False, "mode": "OFF", "version": None}
    for failure in (sqlite3.OperationalError("unavailable"), PgOperationalError("unavailable"), OSError("read failure")):
        with monkeypatch.context() as m:
            def failed_read(_conn):
                raise failure
            m.setattr(policy, "_raw", failed_read)
            assert policy.read_policy() == unavailable
            with db() as conn:
                assert policy.read_policy(conn=conn) == unavailable
    for malformed in ("invalid json", b'{"mode":"RECOMMEND"}', 1):
        with monkeypatch.context() as m:
            m.setattr(policy, "_raw", lambda _conn: malformed)
            assert policy.read_policy() == unavailable
            assert not policy.recommendations_allowed(policy.read_policy())
    with monkeypatch.context() as m:
        def programming_error(_conn):
            raise TypeError("adapter defect")
        m.setattr(policy, "_raw", programming_error)
        with pytest.raises(TypeError, match="adapter defect"):
            policy.read_policy()


def test_studio_today_keeps_first_utc_day_across_midnight(creative_owner, monkeypatch):
    experiment, _variants, links = _links()
    current = datetime.now(timezone.utc).replace(microsecond=0)
    cutoff = current.replace(hour=23, minute=59, second=59)
    next_day = cutoff + timedelta(seconds=2)
    _direct_receipt(links[0], "telegram", ACTOR+1900, current)
    run_event_conversion_bridge_once(batch_size=500)
    times = iter((cutoff, next_day))
    monkeypatch.setattr("services.growth_autopilot._utc_now", lambda: next(times, next_day))
    report = build_studio_experiment_report(staff_id=ACTOR, parameters=(experiment, "today", 24, 0))
    assert "Доказательства неполны" not in report
    assert "незрелых: 1." in report
