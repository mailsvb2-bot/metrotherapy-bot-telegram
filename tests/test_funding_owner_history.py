from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.types import Chat, Message, User

from handlers.admin import ad_funding_cmd
from services import growth_funding_requests as funding
from services.admin_permissions import GROWTH_AD_BUDGET_PERMISSION, set_perm
from services.db import db
from services.growth_budget_reservations import current_budget_policy
from services.messenger.bridge import issue_bridge_token
from services.messenger.entrypoints import register_user_entry
from services.roles import ROLE_ADMIN, grant_role
from test_admin_growth_funding_intent import ACTOR, _native, owner  # noqa: F401
from test_growth_vk_readonly import _account, _response, protected  # noqa: F401


def _link_staff():
    register_user_entry(ACTOR, platform="telegram", external_user_id=str(ACTOR))
    for channel, uid in (("vk", ACTOR+901), ("max", ACTOR+902)):
        token=issue_bridge_token(ACTOR,target_platform=channel,created_from_platform="telegram",created_from_external_user_id=str(ACTOR))
        assert register_user_entry(uid,platform=channel,external_user_id=str(uid),start_payload="bridge_"+token).user_id==ACTOR


async def _report(channel, text, monkeypatch, *, actor=ACTOR, group=False):
    if channel=="telegram":
        answer=AsyncMock()
        monkeypatch.setattr(Message,"answer",answer)
        message=Message(message_id=7,date=datetime.now(timezone.utc),chat=Chat(id=actor,type="group" if group else "private"),
                        from_user=User(id=actor,is_bot=False,first_name="Synthetic"),text=text)
        await ad_funding_cmd(message)
        return "\n".join(call.args[0] for call in answer.await_args_list)
    ext=actor+(901 if channel=="vk" else 902)
    result=_native(channel,ext,text,group=group)
    return "\n".join(reply.text for reply in result[1]) if result is not None else ""


def _prepare(owner, *, actor=ACTOR, key=None):
    return funding.prepare_funding_request(actor_id=actor,provider=owner.provider,account_id=owner.account_id,
        amount_minor=50000,currency="RUB",idempotency_key=key or uuid4().hex)


@pytest.mark.asyncio
async def test_real_private_full_funding_history_and_timeline_all_messengers(owner,monkeypatch):  # noqa: F811
    _link_staff()
    original=current_budget_policy()
    # More than the existing ten recent rows, all actual lifecycle records.
    rows=[]
    for _ in range(12):
        row=_prepare(owner)
        funding.cancel_funding_request(actor_id=ACTOR,request_id=row["request_id"])
        rows.append(row)
    other=ACTOR+800
    grant_role(other,ROLE_ADMIN)
    set_perm(other,GROWTH_AD_BUDGET_PERMISSION,True)
    foreign=_prepare(owner,actor=other)
    funding.cancel_funding_request(actor_id=other,request_id=foreign["request_id"])
    monkeypatch.setattr(funding,"_planning_binding",lambda *a,**k:("a"*64,"b"*64))
    plan=funding.prepare_funding_plan(actor_id=ACTOR,provider=owner.provider,account_id=owner.account_id,
        amount_minor=60000,currency="RUB",idempotency_key="local-plan-history")
    funding.confirm_funding_plan(actor_id=ACTOR,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
    funding.cancel_funding_request(actor_id=ACTOR,request_id=plan["request_id"])
    # All actual historical requests are read without a new provider read, no payment or budget mutation.
    monkeypatch.setattr(funding,"read_funding_account",lambda *a:pytest.fail("provider read during history"))
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *a:pytest.fail("provider transaction read"))
    expected={row["request_id"] for row in rows}|{plan["request_id"]}
    for channel in ("telegram","vk","max"):
        text=await _report(channel,"/adfunding history",monkeypatch)
        assert "История запросов пополнения" in text
        seen=set()
        page_count=0
        while True:
            page_count+=1
            assert page_count<=10
            assert owner.account_id not in text and "https://" not in text
            for line in text.splitlines():
                if line.startswith("/adfunding timeline "):
                    request_id=line.split()[-1]
                    assert request_id not in seen
                    seen.add(request_id)
            next_command=next((line.split(": ",1)[1] for line in text.splitlines() if line.startswith("Следующая страница: ")),None)
            if not next_command:
                break
            text=await _report(channel,next_command,monkeypatch)
        assert seen==expected and page_count>=3 and foreign["request_id"] not in seen
        oldest=await _report(channel,f"/adfunding timeline {rows[0]['request_id']}",monkeypatch)
        assert "История конкретного запроса" in oldest and "validated" in oldest and "cancelled" in oldest
        assert rows[0]["confirmation_token"] not in oldest and owner.account_id not in oldest and "https://" not in oldest
        local=await _report(channel,f"/adfunding timeline {plan['request_id']}",monkeypatch)
        assert "planning_local_only" in local and "planning_handoff_local_only" in local and "cancelled" in local
        assert "не подтверждает платёж" in local and "https://" not in local
        for command in (f"/adfunding history {foreign['request_id']}", f"/adfunding timeline {foreign['request_id']}"):
            denied=await _report(channel,command,monkeypatch)
            assert "Запрос недоступен" in denied and foreign["request_id"] not in denied
        assert not await _report(channel,"/adfunding history",monkeypatch,group=True)
    assert current_budget_policy()==original


@pytest.mark.asyncio
async def test_private_history_tamper_and_rebind_never_disclose(owner,monkeypatch):  # noqa: F811
    _link_staff()
    row=_prepare(owner)
    funding.cancel_funding_request(actor_id=ACTOR,request_id=row["request_id"])
    with db() as conn:
        conn.execute("UPDATE growth_funding_request_history SET reason=? WHERE request_id=? AND version=2",("secret-https://invalid.example",row["request_id"]))
    for channel in ("telegram","vk","max"):
        report=await _report(channel,f"/adfunding timeline {row['request_id']}",monkeypatch)
        assert "История не подтверждена" in report and "secret-" not in report and "cancelled" not in report
        status=await _report(channel,f"/adfunding status {row['request_id']}",monkeypatch)
        assert "Запрос недоступен" in status and "cancelled" not in status and "https://" not in status
        history=await _report(channel,"/adfunding history",monkeypatch)
        assert "История не подтверждена" in history and "secret-" not in history and "cancelled" not in history
    handoff=_prepare(owner)
    funding.confirm_funding_request(actor_id=ACTOR,request_id=handoff["request_id"],confirmation_token=handoff["confirmation_token"])
    with db() as conn:
        conn.execute("UPDATE growth_funding_request_history SET reason=? WHERE request_id=? AND version=2",
                     ("secret-https://invalid.example",handoff["request_id"]))
    for channel in ("telegram","vk","max"):
        attention=await _report(channel,"/adfunding attention",monkeypatch)
        assert "История не подтверждена" in attention and "secret-" not in attention and "https://" not in attention
        status=await _report(channel,f"/adfunding status {handoff['request_id']}",monkeypatch)
        assert "Запрос недоступен" in status and "https://" not in status
    original=funding.read_funding_history_page

    # A verified identity rebind after the actual owned page read cannot
    # disclose the old owner's result even if the new account is another admin.
    from services.accounts.identity import link_channel_to_account
    other=ACTOR+990
    register_user_entry(other,platform="telegram",external_user_id=str(other))
    grant_role(other,ROLE_ADMIN)
    set_perm(other,GROWTH_AD_BUDGET_PERMISSION,True)
    def rebind(*args,**kwargs):
        result=original(*args,**kwargs)
        link_channel_to_account(other,"vk",str(ACTOR+901),verified=True,replace_existing=True)
        return result
    with monkeypatch.context() as m:
        m.setattr(funding,"read_funding_history_page",rebind)
        assert not await _report("vk","/adfunding history",m)

    def revoke(*args,**kwargs):
        result=original(*args,**kwargs)
        set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
        return result
    with monkeypatch.context() as m:
        m.setattr(funding,"read_funding_history_page",revoke)
        denied=await _report("max","/adfunding history",m)
        assert denied=="Нет права на это действие." and row["request_id"] not in denied
    set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,True)
    def detach(*args,**kwargs):
        result=original(*args,**kwargs)
        with db() as conn:
            conn.execute("DELETE FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?", (str(ACTOR),))
        return result
    with monkeypatch.context() as m:
        m.setattr(funding,"read_funding_history_page",detach)
        assert not await _report("telegram","/adfunding history",m)
        assert not await _report("telegram",f"/adfunding status {row['request_id']}",m)


@pytest.mark.parametrize("case", ["lock", "expiry"])
def test_vk_status_recovery_uses_provider_lock_and_expiry_after_contention(protected,monkeypatch,case):  # noqa: F811
    from services import growth_vk_balance as balance, growth_funding_account as account
    from services import growth_vk_campaigns as vk, growth_vk_oauth as oauth

    monkeypatch.setattr("services.admin.is_platform_admin",lambda uid:uid==1)
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator",lambda *a:None)
    get=Mock(side_effect=[_response(_account()),_response({"count":0,"offset":0,"items":[]})])
    monkeypatch.setattr(vk.requests,"get",get)
    monkeypatch.setattr(oauth.requests,"post",Mock(side_effect=AssertionError("never payment/refill")))
    assert balance.probe_vk_funding_balance(1)["state"]=="OBSERVED"
    plan=funding.prepare_funding_plan(actor_id=1,provider="vk_ads",account_id="42",amount_minor=50000,currency="RUB",idempotency_key="vk-readback-race")
    funding.confirm_funding_plan(actor_id=1,request_id=plan["request_id"],confirmation_token=plan["confirmation_token"])
    locks=[]
    real_lock=account.lock_funding_account_observation
    def record_lock(conn,provider,now):
        locks.append(provider)
        return real_lock(conn,provider,now)
    monkeypatch.setattr(account,"lock_funding_account_observation",record_lock)
    observed=funding.read_funding_request(actor_id=1,request_id=plan["request_id"])
    assert observed["official_cabinet_url"]=="https://ads.vk.com/"
    if case=="lock":
        assert locks==["vk_ads"]
        return
    # Hold the real SQLite funding serialization row on another connection.
    # Reader obtains its preliminary clock before it can acquire the lock.
    now=funding._now()
    clock=[now]
    monkeypatch.setattr(funding,"_now",lambda:clock[0])
    started=Event()
    original=funding._lock
    def wait_lock(conn,stamp):
        started.set()
        return original(conn,stamp)
    monkeypatch.setattr(funding,"_lock",wait_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db() as holder:
            original(holder,now)
            future=pool.submit(funding.read_funding_request,actor_id=1,request_id=plan["request_id"])
            assert started.wait(3)
            assert not future.done()
            clock[0]=now+timedelta(hours=25)
        expired=future.result(timeout=10)
    assert expired["status"]=="expired" and expired["official_cabinet_url"] is None
    assert expired["credited_at"] is None and get.call_count==2


@pytest.mark.asyncio
async def test_exact_timeline_keyset_rotation_and_synthetic_confirmed_evidence(owner,monkeypatch):  # noqa: F811
    from dataclasses import replace
    import re

    _link_staff()
    cap=replace(owner,transactions_read_supported=True)
    monkeypatch.setattr(funding,"read_funding_account",lambda *a:cap)
    item=_prepare(cap,key="replayed-funding")
    tokens={item["confirmation_token"]}
    for _ in range(12):
        again=_prepare(cap,key="replayed-funding")
        assert again["request_id"]==item["request_id"]
        tokens.add(again["confirmation_token"])
    assert len(tokens)==13
    handoff=funding.confirm_funding_request(actor_id=ACTOR,request_id=item["request_id"],confirmation_token=again["confirmation_token"])
    now=datetime.now(timezone.utc)
    evidence=funding.FundingProviderEvidence(cap.provider,cap.account_id,item["request_id"],50000,"RUB",
        "synthetic-provider-private-transaction","credited",now,now,"f"*64)
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *_:evidence)
    assert funding.verify_funding_request(actor_id=ACTOR,request_id=item["request_id"])["status"]=="credited"
    monkeypatch.setattr(funding,"read_funding_account",lambda *a:pytest.fail("provider read during timeline"))
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *a:pytest.fail("provider transaction read during timeline"))
    for channel in ("telegram","vk","max"):
        command=f"/adfunding timeline {item['request_id']}"
        versions=[]
        while command:
            page=await _report(channel,command,monkeypatch)
            assert "не новая проверка провайдера" in page and "Текущая локальная версия: " in page
            assert cap.account_id not in page and evidence.transaction_id not in page and "https://" not in page
            assert all(token not in page for token in tokens)
            versions.extend(int(value) for value in re.findall(r"^v([0-9]+) ·",page,re.MULTILINE))
            command=next((line.split(": ",1)[1] for line in page.splitlines() if line.startswith("Следующая страница: ")),None)
        assert versions==list(range(16,0,-1))

@pytest.mark.asyncio
@pytest.mark.parametrize("channel", ["telegram", "vk", "max"])
async def test_history_disclosure_fence_in_all_funding_views(channel,owner,monkeypatch):  # noqa: F811
    from services import admin_growth_funding_ui as view
    _link_staff()
    row=_prepare(owner)
    funding.cancel_funding_request(actor_id=ACTOR,request_id=row["request_id"])
    real=view.read_funding_view
    calls=[]
    commands=("/adfunding","/adfunding balance","/adfunding forecast","/adfunding vk")
    def passive(actor,**flags):
        # Exercise the actual passive funding history read under all four UI
        # selectors; provider-specific observations have separate fixtures.
        calls.append(flags)
        return real(actor)
    monkeypatch.setattr(view,"read_funding_view",passive)
    for command in commands:
        report=await _report(channel,command,monkeypatch)
        assert "История запросов" in report and row["request_id"] in report and owner.account_id not in report
    assert [tuple(bool(flags.get(key)) for key in ("probe_direct","probe_forecast","probe_vk")) for flags in calls] == [
        (False,False,False),(True,False,False),(False,True,False),(False,False,True)]
    other=ACTOR+997
    if channel=="vk":
        from services.accounts.identity import link_channel_to_account
        register_user_entry(other,platform="telegram",external_user_id=str(other))
        grant_role(other,ROLE_ADMIN)
        set_perm(other,GROWTH_AD_BUDGET_PERMISSION,True)
    def change_during_read(actor,**flags):
        result=passive(actor,**flags)
        if channel=="telegram":
            with db() as conn:
                conn.execute("DELETE FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?", (str(ACTOR),))
        elif channel=="vk":
            link_channel_to_account(other,"vk",str(ACTOR+901),verified=True,replace_existing=True)
        else:
            set_perm(ACTOR,GROWTH_AD_BUDGET_PERMISSION,False)
        return result
    monkeypatch.setattr(view,"read_funding_view",change_during_read)
    withheld=await _report(channel,"/adfunding forecast",monkeypatch)
    assert row["request_id"] not in withheld and ("История запросов" not in withheld)
    if channel=="max":
        assert withheld=="Нет права на это действие."
    else:
        assert not withheld
    # The moved/detached identity or revoked owner permission cannot recover
    # the old historical record through another menu or balance route.
    monkeypatch.setattr(view,"read_funding_view",passive)
    for command in commands:
        denied=await _report(channel,command,monkeypatch)
        assert row["request_id"] not in denied


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["database", "os", "malformed", "snapshot"])
async def test_private_telegram_funding_read_fails_closed_on_identity_failure(failure, owner, monkeypatch):  # noqa: F811
    from sqlite3 import DatabaseError
    from services.accounts.identity import AccountIdentitySnapshotUnavailable
    from services import admin_growth_funding_ui as view

    _link_staff()
    assert await _report("telegram", "/adfunding history", monkeypatch)
    errors = {
        "database": DatabaseError,
        "os": OSError,
        "malformed": ValueError,
        "snapshot": AccountIdentitySnapshotUnavailable,
    }

    def unavailable(*_args, **_kwargs):
        raise errors[failure]("synthetic unavailable identity")

    monkeypatch.setattr("services.accounts.identity.read_account_identity_binding", unavailable)
    monkeypatch.setattr(view, "read_funding_view", lambda *_a, **_k: pytest.fail("unverified actor read"))
    monkeypatch.setattr(funding, "read_funding_history_page", lambda *_a, **_k: pytest.fail("unverified actor history"))
    assert not await _report("telegram", "/adfunding", monkeypatch)
    assert not await _report("telegram", "/adfunding history", monkeypatch)
