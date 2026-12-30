from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from urllib.parse import parse_qs, urlparse

from handlers import admin, info
from runtime import messenger_ingress, messenger_payloads, messenger_webhooks
from services import growth_click_tracking as growth
from services.admin_ad_links import create_ad_link
from services.db import db, tx
from services.growth_conversion_event_bridge import run_event_conversion_bridge_once
from services.growth_conversion_hub import external_conversion_readiness, format_external_conversion_readiness, enqueue_conversion_dry_run_tx
from services.growth_conversion_runtime_report import build_owner_conversion_hub_report
from services.growth_goal_mapping import external_delivery_policy
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from test_admin_creative_planning import ACTOR, creative_owner  # noqa:F401
from test_growth_direct_diagnosis import _direct_receipt
from test_growth_studio_experiment import _rub_purchase, _stars_purchase

USER=ACTOR+5000


async def _telegram(uid, command, *, group=False):
    message=SimpleNamespace(text=command,from_user=SimpleNamespace(id=uid),chat=SimpleNamespace(id=uid,type="group" if group else "private"),answer=AsyncMock(),message_id=1)
    await info.cmd_external_conversion_privacy(message)
    return "\n".join(call.args[0] for call in message.answer.await_args_list)


def _native(platform, external, command, *, group=False, forged=False):
    if platform=="vk":
        payload={"object":{"message":{"from_id":external,"peer_id":2000001000 if group else external,"text":command if not forged else "start"}}}
        if forged:
            payload["object"]["message"]["payload"]={"command":command}
        extracted=messenger_payloads.extract_vk_message(payload)
        event_type="message_new"
    else:
        payload={"message":{"sender":{"user_id":external},"recipient":{"chat_type":"chat" if group else "dialog"},"body":{"text":command if not forged else "start"}}}
        if forged:
            payload["message"]["body"]["payload"]={"command":command}
        extracted=messenger_payloads.extract_max_message(payload)
        event_type="message_created"
    if group or forged:
        assert extracted is None or extracted.get("text")!=command
        return None
    assert extracted is not None and extracted["text"]==command
    event="external-refusal-"+uuid4().hex
    ok, actor, count=messenger_ingress._process_and_persist(platform=platform,event_key=event,payload=payload,
                           extracted=extracted,normalized_text=command,event_type=event_type)
    assert ok and count>=1
    with db() as conn:
        raw=conn.execute("SELECT replies_json FROM messenger_delivery_outbox WHERE platform=? AND event_key=?",(platform,event)).fetchone()[0]
    return actor,"\n".join(item["text"] for item in json.loads(raw))


def _linked_user():
    assert register_user_entry(USER,platform="telegram",external_user_id=str(USER)).user_id==USER
    for platform, external in (("vk",USER+1),("max",USER+2)):
        token=issue_bridge_token(USER,target_platform=platform,created_from_platform="telegram",created_from_external_user_id=str(USER))
        assert register_user_entry(external,platform=platform,external_user_id=str(external),start_payload="bridge_"+token).user_id==USER


@pytest.mark.asyncio
async def test_external_refusal_is_distinct_durable_native_private_and_account_scoped(creative_owner):
    _linked_user()
    assert "Разрешение на передачу не предоставлено" in await _telegram(USER,"/conversionprivacy")
    assert await _telegram(USER,"/conversionoff",group=True)==""
    assert _native("vk",USER+1,"/conversionoff",group=True) is None
    assert _native("max",USER+2,"/conversionoff",group=True) is None
    assert _native("vk",USER+1,"/conversionoff",forged=True) is None
    assert _native("max",USER+2,"/conversionoff",forged=True) is None
    link=create_ad_link("organic",campaign="local-only",creative="one")
    now=datetime.now(timezone.utc).replace(microsecond=0)-timedelta(hours=1)
    assert _direct_receipt(link,"telegram",USER,now)==USER
    from services.funnel_analytics import direct_entry_breakdown
    assert direct_entry_breakdown()["platforms"]["telegram"]["starts"]==1
    assert _native("vk",USER+1,"/conversionoff")[0]==USER
    assert "отказ сохранён" in _native("max",USER+2,"/conversionprivacy")[1]
    assert "отказ сохранён" in await _telegram(USER,"/conversionoff")
    assert "отказ сохранён" in _native("max",USER+2,"/conversionoff")[1]
    with db() as conn:
        rows=conn.execute("SELECT meta FROM events WHERE user_id=? AND name='growth_external_conversion_refused'",(USER,)).fetchall()
        assert len(rows)==1 and json.loads(rows[0][0])=={"purpose":"external_ad_conversion","decision":"refused","version":1}
        assert conn.execute("SELECT COUNT(*) FROM events WHERE user_id=? AND name='growth_measurement_withdrawn'",(USER,)).fetchone()[0]==0
        assert growth.external_conversion_preference_in_conn(conn,USER)=="refused"
        assert growth.external_conversion_preference_in_conn(conn,USER+99)=="default_denied"
    assert direct_entry_breakdown()["platforms"]["telegram"]["starts"]==1
    assert "Разрешение на передачу не предоставлено" in await _telegram(USER+99,"/conversionprivacy")
    for provider in ("yandex_metrika","yandex_direct","vk_ads"):
        for kind in ("payment_success","first_purchase","gift_paid","bot_start","mood_score"):
            assert external_delivery_policy(kind,provider)[0]=="blocked"
    assert growth.external_conversion_privacy_action("/conversionon") is None
    from services.growth_yandex_metrika import YandexMetrika, MetrikaBlocked
    with pytest.raises(MetrikaBlocked,match="privacy_review_required"):
        YandexMetrika(counter_id=123,oauth_token="synthetic-no-call").upload_offline_conversions([{"Yclid":"synthetic-forbidden"}])
    with db() as conn,tx(conn):
        conn.execute("UPDATE events SET meta=? WHERE user_id=? AND name='growth_external_conversion_refused'",('{"purpose":"external_ad_conversion","decision":"granted","decision":"refused","version":1}',USER))
    assert "Состояние отказа не подтверждено" in await _telegram(USER,"/conversionprivacy")
    assert "Не удалось подтвердить" in await _telegram(USER,"/conversionoff")
    # Privacy erasure removes behavioral refusal marker, but never changes default denial.
    from services.privacy_controls import erase_user_behavioral_data
    erase_user_behavioral_data(USER)
    with db() as conn:
        assert growth.external_conversion_preference_in_conn(conn,USER)=="default_denied"
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0").fetchone()[0]==0


@pytest.mark.asyncio
async def test_actual_purchase_readiness_all_three_direct_and_site_with_refunds_and_withdrawal(creative_owner,monkeypatch):
    monkeypatch.setenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED","1")
    monkeypatch.setenv("TELEGRAM_STARS_PRICING_MODE","explicit")
    direct_link=create_ad_link("yandex_direct",campaign="no-label-export",creative="local-only")
    vk_link=create_ad_link("vk_ads",campaign="vk-local-label",creative="local-only")
    site_link=create_ad_link("organic",campaign="chooser-local-only",creative="site")
    report_now=datetime.now(timezone.utc).replace(microsecond=0)+timedelta(minutes=1)
    monkeypatch.setattr("services.growth_conversion_hub._utc_now",lambda:report_now)
    start_at=report_now-timedelta(hours=48)
    tg=_direct_receipt(direct_link,"telegram",USER,start_at)
    vk=_direct_receipt(direct_link,"vk",USER+10,start_at)
    max_buyer=_direct_receipt(vk_link,"max",USER+20,start_at)
    _stars_purchase(tg,"local-stars-refund",start_at,2,monkeypatch)
    _stars_purchase(tg,"local-stars-unchanged",start_at,3,monkeypatch)
    _rub_purchase(vk,"local-vk-partial",start_at,"vk")
    _rub_purchase(vk,"local-vk-unchanged",start_at,"vk")
    _rub_purchase(max_buyer,"local-max-unchanged",start_at,"max")
    from services.payments.telegram_stars_refunds import prepare_stars_refund,claim_stars_refund_attempt,mark_stars_refund_provider_succeeded,complete_stars_refund
    from services.payments.yookassa_refunds import record_yookassa_refund
    prepared = prepare_stars_refund("local-stars-refund",requested_by=ACTOR)
    claimed = claim_stars_refund_attempt("local-stars-refund",attempt=prepared.attempt)
    mark_stars_refund_provider_succeeded("local-stars-refund",attempt=claimed.attempt)
    complete_stars_refund("local-stars-refund")
    assert record_yookassa_refund({"event":"refund.succeeded","object":{"id":"local-vk-partial-refund","status":"succeeded","payment_id":"local-vk-partial","amount":{"value":"23.00","currency":"RUB"}}}).ok
    site_buyer=register_user_entry(USER+30,platform="vk",external_user_id=str(USER+30)).user_id
    app=web.Application(); messenger_webhooks._register_growth_routes(app)
    async with TestClient(TestServer(app)) as client:
        path=f"/pay/r/{site_link['payload']}/vk"
        no=await client.get(path,allow_redirects=False)
        assert parse_qs(urlparse(no.headers["Location"]).query)["ref"]==["acq_none"]
        yes=await client.post(path,headers={"Origin":"https://local-fixture.invalid"},data={"measurement":"allow"},allow_redirects=False)
        receipt=parse_qs(urlparse(yes.headers["Location"]).query)["ref"][0]
    assert growth.redeem_measurement_ticket(site_buyer,platform="vk",token=receipt)
    with db() as conn,tx(conn):
        conn.execute("UPDATE events SET created_at=? WHERE user_id=? OR name IN ('ad_click_redirect','messenger_choice')",(start_at.isoformat(),site_buyer))
    _rub_purchase(site_buyer,"local-site-unchanged",start_at,"vk")
    assert "отказ сохранён" in await _telegram(USER,"/conversionoff")
    run_event_conversion_bridge_once(batch_size=500)
    ready=external_conversion_readiness("all")
    assert ready["complete"] and ready["dispatch_allowed"] is False and ready["eligible"]==ready["submitted"]==ready["confirmed"]==0
    assert ready["counts"]=={"verified_local_only":4,"reversed_or_partial":2}
    assert ready["lanes"]=={"direct:telegram":1,"direct:vk":1,"direct:max":1,"chooser:vk":1}
    assert ready["preferences"]=={"refused":1,"default_denied":3}
    assert ready["sources"]=={
        "yandex_direct":{"lanes":{"direct:telegram":1,"direct:vk":1},"preferences":{"refused":1,"default_denied":1}},
        "vk_ads":{"lanes":{"direct:max":1},"preferences":{"default_denied":1}},
        "organic":{"lanes":{"chooser:vk":1},"preferences":{"default_denied":1}},
    }
    # Labels in an edited registration/outbox cannot establish evidence.
    with db() as conn,tx(conn):
        conn.execute("UPDATE admin_ad_links SET source='telegram_ads' WHERE id=?",(direct_link["id"],))
    changed=external_conversion_readiness("all")
    assert set(changed["sources"])=={"vk_ads","organic"}
    assert changed["counts"]["unverified"]==4
    with db() as conn,tx(conn):
        conn.execute("UPDATE admin_ad_links SET source='yandex_direct' WHERE id=?",(direct_link["id"],))
    report=build_owner_conversion_hub_report("all",staff_id=ACTOR)
    assert "Готовность внешних конверсий" in report and "Подтверждённые покупки с действующей локальной привязкой без изменения суммы: 4" in report
    assert "Яндекс Директ: TG 1/0, VK 1/0, MAX 0/0" in report
    assert "VK Реклама: TG 0/0, VK 0/0, MAX 1/0" in report
    assert "Органический трафик: TG 0/0, VK 0/1, MAX 0/0" in report
    assert "локальная атрибуция; не доказательство рекламного клика или расхода" in report
    assert "Подключения для конверсий ·" not in report  # ordinary staff is not owner
    assert "local-stars" not in report and "local-max" not in report and str(USER) not in report and "no-label-export" not in report
    message=SimpleNamespace(from_user=SimpleNamespace(id=ACTOR),chat=SimpleNamespace(type="private",id=ACTOR),text="/adfunding conversion-hub all",answer=AsyncMock(),message_id=1)
    await admin.ad_funding_cmd(message)
    assert "Готовность внешних конверсий" in "\n".join(call.args[0] for call in message.answer.await_args_list)
    for platform,external in (("vk",ACTOR+101),("max",ACTOR+102)):
        actor,text=_native(platform,external,"/adfunding conversion-hub all")
        assert actor==ACTOR and "Готовность внешних конверсий" in text
        assert "Яндекс Директ: TG 1/0, VK 1/0, MAX 0/0" in text
    with db() as conn,tx(conn):
        conn.execute("UPDATE payments SET processing_status='refund_action_required' WHERE provider_charge_id='local-max-unchanged'")
    growth.withdraw_local_measurement(site_buyer,platform="vk")
    after=external_conversion_readiness("all")
    assert after["counts"]=={"verified_local_only":2,"reversed_or_partial":2,"refund_review":1,"local_withdrawn":1}
    assert after["preferences"]=={"refused":1,"default_denied":1}
    assert after["sources"]=={"yandex_direct":{"lanes":{"direct:telegram":1,"direct:vk":1},
                                                           "preferences":{"refused":1,"default_denied":1}}}
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0 OR target_provider<>'none'").fetchone()[0]==0
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]==6


def test_readiness_bounded_unbound_and_duplicate_identity_never_authorizes(creative_owner):
    register_user_entry(USER,platform="telegram",external_user_id=str(USER))
    with db() as conn,tx(conn):
        result=enqueue_conversion_dry_run_tx(conn,conversion_type="payment_success",source_platform="yookassa",source_event="succeeded",external_event_id="fake-unbound",user_id=USER,amount_minor=123)
        assert result.inserted
        assert enqueue_conversion_dry_run_tx(conn,conversion_type="payment_success",source_platform="yookassa",source_event="succeeded",external_event_id="fake-unbound",user_id=USER,amount_minor=123).inserted is False
    assert external_conversion_readiness("all")["counts"]=={"unbound":1}
    with db() as conn,tx(conn):
        conn.execute("INSERT INTO growth_conversion_outbox(conversion_type,source_platform,source_event,external_event_id,user_id,amount_minor,currency,attribution_json,payload_json,target_provider,mode,status,dispatch_allowed,idempotency_key,created_at) SELECT conversion_type,source_platform,source_event,external_event_id,user_id,amount_minor,currency,attribution_json,payload_json,target_provider,mode,status,dispatch_allowed,?,created_at FROM growth_conversion_outbox WHERE id=?",("synthetic-duplicate",result.row_id))
    assert external_conversion_readiness("all")["counts"]=={"duplicate_identity":2}
    with db() as conn,tx(conn):
        for n in range(199):
            assert enqueue_conversion_dry_run_tx(conn,conversion_type="payment_success",source_platform="yookassa",source_event="succeeded",external_event_id=f"fake-bounded-{n}",user_id=USER,amount_minor=123).inserted
    snapshot=external_conversion_readiness("all")
    assert snapshot["complete"] is False and snapshot["counts"]=={} and snapshot["sources"]=={} and snapshot["eligible"]==0
    assert "200" in format_external_conversion_readiness("all") and "Полнота не подтверждена" in format_external_conversion_readiness("all")

@pytest.mark.asyncio
async def test_conversion_configuration_owner_and_private_inline_parity(creative_owner, monkeypatch):
    from handlers.admin_reports import growth_autopilot as ui
    from services.roles import revoke_role

    # Staff report retains verified source aggregates, not owner's connection
    # settings. A stale role and a group/foreign callback cannot disclose it.
    safe, edit = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ui,"safe_answer_callback",safe)
    monkeypatch.setattr(ui,"safe_edit_report",edit)
    callback=SimpleNamespace(data="admin:growth:autopilot:conversions:all",
        message=SimpleNamespace(chat=SimpleNamespace(type="group",id=-100)),
        from_user=SimpleNamespace(id=ACTOR))
    ctx=SimpleNamespace(uid=ACTOR)
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==0
    callback.message.chat=SimpleNamespace(type="private",id=ACTOR+1)
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==0
    callback.message.chat=SimpleNamespace(type="private",id=ACTOR)
    callback.from_user.id=ACTOR+1
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==0
    callback.from_user.id=ACTOR
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==1 and "Подключения для конверсий ·" not in edit.await_args.args[1]
    revoke_role(ACTOR,"admin")
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==1

    # Same *existing* owner configuration authority across all three channels,
    # no provider probes, access-token disclosure, consent fabrication or send.
    monkeypatch.setattr("services.admin.ADMIN_IDS",[ACTOR])
    monkeypatch.delenv("GROWTH_YANDEX_OAUTH_TOKEN_FILE",raising=False)
    monkeypatch.setenv("GROWTH_YANDEX_TOKEN","private-fixture-token")
    monkeypatch.setenv("GROWTH_YANDEX_CLIENT_LOGIN","private-fixture-account")
    monkeypatch.setenv("GROWTH_METRIKA_ENABLED","true")
    monkeypatch.setenv("GROWTH_METRIKA_COUNTER_ID","198765432")
    monkeypatch.setenv("GROWTH_METRIKA_OAUTH_TOKEN","private-counter-token")
    monkeypatch.setenv("GROWTH_VK_ADS_ENABLED","true")
    monkeypatch.delenv("GROWTH_VK_ADS_OAUTH_TOKEN_FILE",raising=False)
    monkeypatch.setenv("GROWTH_VK_ADS_ACCESS_TOKEN","private-vk-token")
    monkeypatch.setenv("GROWTH_VK_ADS_ACCOUNT_ID","private-vk-account")
    def forbidden(*args,**kwargs):
        pytest.fail("passive conversion report attempted external provider read or mutation")
    monkeypatch.setattr("requests.get",forbidden)
    monkeypatch.setattr("requests.post",forbidden)
    monkeypatch.setattr("services.growth_yandex_campaigns.YandexCampaigns.connection_readiness",forbidden)
    monkeypatch.setattr("services.growth_yandex_metrika.YandexMetrika.reconcile_goals",forbidden)
    monkeypatch.setattr("services.growth_provider_readiness.probe_vk_readonly",forbidden)

    def verify(text):
        assert "Подключения для конверсий · только локальная конфигурация" in text
        assert "Директ: кабинет и OAuth настроены" in text
        assert "Метрика: счётчик и OAuth настроены" in text
        assert "VK Реклама: CONTRACT_UNVERIFIED" in text
        assert "здесь не проверялись" in text and "Отправка запрещена" in text
        for secret in ("private-fixture","198765432","private-counter-token","private-vk"):
            assert secret not in text
    assert await ui.run(callback,None,ctx,None)
    verify(edit.await_args.args[1])
    message=SimpleNamespace(from_user=SimpleNamespace(id=ACTOR),chat=SimpleNamespace(type="private",id=ACTOR),
                            text="/adfunding conversion-hub all",answer=AsyncMock(),message_id=1)
    await admin.ad_funding_cmd(message)
    verify("\n".join(call.args[0] for call in message.answer.await_args_list))
    for channel, external in (("vk",ACTOR+101),("max",ACTOR+102)):
        actor,text=_native(channel,external,"/adfunding conversion-hub all")
        assert actor==ACTOR
        verify(text)

    # Revoke the owner role after the passive snapshot is built but before the
    # aggregate can leave the private callback. The canonical wrapper rechecks.
    from services import admin as staff_authority, growth_provider_readiness as provider_readiness
    original = provider_readiness.build_provider_readiness_snapshot
    def revoked_during_read(staff_id, probe=""):
        snapshot = original(staff_id, probe)
        staff_authority.ADMIN_IDS = []
        return snapshot
    monkeypatch.setattr(provider_readiness,"build_provider_readiness_snapshot",revoked_during_read)
    prior_edits = edit.await_count
    assert await ui.run(callback,None,ctx,None)
    assert edit.await_count==prior_edits and "Нет доступа" in safe.await_args.args[1]
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM growth_conversion_outbox WHERE dispatch_allowed<>0 OR target_provider<>'none'").fetchone()[0]==0


def test_conversion_report_expected_failures_remain_private(creative_owner, monkeypatch):
    import sqlite3
    from psycopg import OperationalError
    from services import growth_conversion_runtime_report as report
    from services import growth_provider_readiness as provider

    monkeypatch.setattr("services.admin.ADMIN_IDS", [ACTOR])
    base = "Подтверждённая локальная аналитика"
    monkeypatch.setattr(report, "build_growth_conversion_runtime_report", lambda period: base)

    def fail_with(error):
        def fail(*args, **kwargs):
            raise error
        return fail

    for error in (sqlite3.OperationalError("private-db"), OperationalError("private-pg"),
                  OSError("private-file"), ValueError("private-config"),
                  RuntimeError("private-runtime")):
        with monkeypatch.context() as m:
            m.setattr(provider, "build_provider_readiness_snapshot", fail_with(error))
            text = report.build_owner_conversion_hub_report("all", staff_id=ACTOR)
            assert base in text
            assert "локальная конфигурация недоступна" in text
            assert "private-" not in text
    with monkeypatch.context() as m:
        m.setattr(provider, "build_provider_readiness_snapshot", fail_with(PermissionError("revoked")))
        with pytest.raises(PermissionError):
            report.build_owner_conversion_hub_report("all", staff_id=ACTOR)
    for error in (sqlite3.OperationalError("private-db"), OperationalError("private-pg"), OSError("private-file")):
        with monkeypatch.context() as m:
            m.setattr(report, "build_growth_conversion_runtime_report", fail_with(error))
            m.setattr(provider, "build_provider_readiness_snapshot",
                      lambda *args, **kwargs: pytest.fail("provider configuration after failed canonical report"))
            text = report.build_owner_conversion_hub_report("all", staff_id=ACTOR)
            assert "Данные конверсий недоступны" in text
            assert "private-" not in text
    with monkeypatch.context() as m:
        m.setattr(report, "build_growth_conversion_runtime_report", fail_with(PermissionError("revoked")))
        with pytest.raises(PermissionError):
            report.build_owner_conversion_hub_report("all", staff_id=ACTOR)
