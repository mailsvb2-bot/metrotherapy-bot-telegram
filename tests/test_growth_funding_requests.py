from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from services import growth_funding_requests as funding
from services.growth_funding_account import AdvertisingFundingCapabilities, read_funding_account
from services.growth_budget_reservations import current_budget_policy
from services.db import db


def _setup(monkeypatch, provider="yandex_direct"):
    account = "synthetic-" + uuid4().hex
    now = datetime.now(timezone.utc)
    clock = [now]
    monkeypatch.setattr(funding, "_now", lambda: clock[0])
    monkeypatch.setattr("services.admin.is_platform_admin", lambda actor: actor in (1, 2))
    monkeypatch.setattr("services.growth_apply_gateway.require_campaign_operator", lambda actor, action: None)
    hostname = "direct.yandex.ru" if provider == "yandex_direct" else "ads.vk.com"
    cap = AdvertisingFundingCapabilities(provider, account, transactions_read_supported=True,
        supported_currencies=("RUB",), minimum_amount_minor=100, maximum_amount_minor=100_000,
        verified=True, verified_at=now, account_identity_verified=True, manual_provider_url=f"https://{hostname}/")
    capability = [cap]
    monkeypatch.setattr(funding, "read_funding_account", lambda p, a: capability[0])
    args = dict(actor_id=1, provider=provider, account_id=account, amount_minor=50_000, currency="RUB",
                idempotency_key="test-key-" + uuid4().hex)
    return args, clock, capability


@pytest.mark.parametrize("provider", ["yandex_direct", "vk_ads"])
def test_funding_manual_exact_evidence_lifecycle(monkeypatch, provider):
    args, clock, caps = _setup(monkeypatch, provider)
    budget = current_budget_policy()
    first = funding.prepare_funding_request(**args)
    assert first["status"] == "validated" and first["manual_provider_url"] is None
    request_id = first["request_id"]
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["status"] == "validated"
    assert "confirmation_token" not in funding.read_funding_request(actor_id=1,request_id=request_id)
    again = funding.prepare_funding_request(**args)
    assert again["request_id"] == request_id and again["confirmation_token"] != first["confirmation_token"]
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=first["confirmation_token"])
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_request(**{**args,"amount_minor":50_001})
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_request(actor_id=2,request_id=request_id,confirmation_token=again["confirmation_token"])
    with pytest.raises(PermissionError):
        funding.read_funding_request(actor_id=3,request_id=request_id)
    handoff = funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=again["confirmation_token"])
    assert handoff["status"] == "manual_provider_payment_required"
    assert handoff["manual_provider_url"] == caps[0].manual_provider_url
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["manual_provider_url"] == caps[0].manual_provider_url
    assert funding.list_funding_requests(actor_id=1)[0]["manual_provider_url"] is None
    assert not funding.list_funding_requests(actor_id=2)
    assert current_budget_policy() == budget
    with pytest.raises(funding.FundingRequestBlocked):
        funding.cancel_funding_request(actor_id=1,request_id=request_id)
    assert funding.mark_funding_verification_pending(actor_id=1,request_id=request_id)["status"] == "verification_pending"
    assert funding.verify_funding_request(actor_id=1,request_id=request_id)["status"] == "reconciliation_required"
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_request(**{**args,"idempotency_key":"another"})
    # Balance and unrelated transaction evidence can never mark this paid.
    proof = funding.FundingProviderEvidence(provider,args["account_id"],request_id,50_000,"RUB","synthetic-tx",
        "credited",clock[0],clock[0],"f"*64)
    for wrong in (replace(proof,request_id="foreign"),replace(proof,account_id="other"),replace(proof,amount_minor=50_001),
                  replace(proof,currency="USD"),replace(proof,status="pending"),replace(proof,observed_at=clock[0]+timedelta(seconds=1))):
        monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda request: wrong)
        assert funding.verify_funding_request(actor_id=1,request_id=request_id)["status"] == "reconciliation_required"
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda request: proof)
    credited = funding.verify_funding_request(actor_id=1,request_id=request_id)
    assert credited["status"] == "credited" and credited["credited_at"] == clock[0].isoformat()
    assert funding.verify_funding_request(actor_id=1,request_id=request_id) == credited
    assert current_budget_policy() == budget
    assert funding.read_funding_request_history(actor_id=1,request_id=request_id)[0]["status"] == "credited"
    with pytest.raises(funding.FundingRequestBlocked):
        funding.read_funding_request_history(actor_id=2,request_id=request_id)
    with db() as conn:
        row=conn.execute("SELECT * FROM growth_funding_requests WHERE request_id=?",(request_id,)).fetchone()
        assert row["external_transaction_digest"] != proof.transaction_id
        assert row["confirmation_digest"] is None and row["evidence_digest"] == "f"*64
        history=conn.execute("SELECT status FROM growth_funding_request_history WHERE request_id=? ORDER BY version",(request_id,)).fetchall()
        assert [r["status"] for r in history] == ["validated","validated","manual_provider_payment_required",
            "verification_pending","reconciliation_required","credited"]
    # One provider transaction cannot mark a second request credited.
    second = funding.prepare_funding_request(**{**args,"idempotency_key":"other"})
    request2 = second["request_id"]
    funding.confirm_funding_request(actor_id=1,request_id=request2,confirmation_token=second["confirmation_token"])
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda request: replace(proof,request_id=request2))
    assert funding.verify_funding_request(actor_id=1,request_id=request2)["status"] == "reconciliation_required"


def test_invalid_capability_permissions_expiry_and_concurrency(monkeypatch):
    args, clock, caps = _setup(monkeypatch)
    original=caps[0]
    for wrong in (replace(original,verified=False),replace(original,account_identity_verified=False),
                  replace(original,account_id="foreign"),replace(original,verified_at=clock[0]-timedelta(hours=1)),
                  replace(original,manual_provider_url="https://direct.yandex.ru/?redirect=https://example.com"),
                  replace(original,manual_provider_url="https://direct.yandex.ru.evil/")):
        caps[0]=wrong
        with pytest.raises(funding.FundingRequestBlocked):
            funding.prepare_funding_request(**args)
    caps[0]=original
    for overrides in ({"currency":"USD"},{"amount_minor":True},{"amount_minor":99},{"amount_minor":100001}):
        with pytest.raises(funding.FundingRequestBlocked):
            funding.prepare_funding_request(**{**args,**overrides})
    # Two distinct operations cannot create concurrent unresolved requests.
    def prepare(key):
        try:return funding.prepare_funding_request(**{**args,"idempotency_key":key})
        except funding.FundingRequestBlocked:return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(prepare,["race-one","race-two"]))
    first,=[r for r in results if r is not None]
    request_id=first["request_id"]
    clock[0]+=timedelta(minutes=16)
    caps[0]=replace(original,verified_at=clock[0])
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["status"]=="expired"
    second=funding.prepare_funding_request(**args)
    request_id=second["request_id"]
    caps[0]=replace(caps[0],maximum_amount_minor=90_000)
    with pytest.raises(funding.FundingRequestBlocked):
        funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=second["confirmation_token"])
    caps[0]=replace(original,verified_at=clock[0])
    ack=funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=second["confirmation_token"])
    assert ack["status"]=="manual_provider_payment_required"
    caps[0]=replace(caps[0],verified=False)
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["manual_provider_url"] is None
    clock[0]+=timedelta(days=2)
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["status"]=="reconciliation_required"
    caps[0]=replace(original,verified_at=clock[0])
    with pytest.raises(funding.FundingRequestBlocked):
        funding.prepare_funding_request(**{**args,"idempotency_key":"unsafe-repeat"})
    # The actual unverified default never exposes an account-bound payment method.
    for provider in ("yandex_direct","vk_ads"):
        actual=read_funding_account(provider,"123")
        assert not actual.verified and not actual.account_identity_verified and actual.manual_provider_url is None
        assert actual.official_cabinet_url and not actual.supported_currencies


def test_privacy_export_uses_staff_not_numeric_external_cabinet_identity(monkeypatch):
    from services.privacy_controls import export_user_data_snapshot
    from services.privacy_manifest import validate_privacy_manifest

    args, _, caps = _setup(monkeypatch)
    args["account_id"] = "885400"
    caps[0] = replace(caps[0], account_id=args["account_id"])
    item = funding.prepare_funding_request(**args)
    own = export_user_data_snapshot(1)["tables"]
    foreign = export_user_data_snapshot(885400)["tables"]
    assert item["request_id"] in {row["request_id"] for row in own["growth_funding_requests"]}
    assert foreign["growth_funding_requests"] == []
    assert foreign["growth_funding_request_history"] == []
    with db() as conn:
        assert validate_privacy_manifest(conn).ok


def test_invalid_funding_inputs_cancellation_and_terminal_idempotency(monkeypatch):
    args, clock, caps = _setup(monkeypatch)
    before=current_budget_policy()
    for change in ({"provider":"telegram_ads"}, {"account_id":"not an account"}, {"currency":"rub"},
                   {"idempotency_key":"bad key"}, {"amount_minor":0}):
        with pytest.raises(funding.FundingRequestBlocked,match="Некорректный запрос"):
            funding.prepare_funding_request(**{**args,**change})
    with pytest.raises(PermissionError):
        funding.prepare_funding_request(**{**args,"actor_id":True})
    with pytest.raises(funding.FundingRequestBlocked):
        funding.list_funding_requests(actor_id=1,limit=0)
    for invalid_url in (None, "http://direct.yandex.ru/", "https://[invalid"):
        original=caps[0]
        caps[0]=replace(original,manual_provider_url=invalid_url)
        with pytest.raises(funding.FundingRequestBlocked):
            funding.prepare_funding_request(**args)
        caps[0]=original
    item=funding.prepare_funding_request(**args)
    request_id=item["request_id"]
    with pytest.raises(funding.FundingRequestBlocked,match="Некорректное подтверждение"):
        funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token="x"*129)
    with pytest.raises(funding.FundingRequestBlocked,match="ещё не допускает"):
        funding.mark_funding_verification_pending(actor_id=1,request_id=request_id)
    original=caps[0]
    caps[0]=replace(original,maximum_amount_minor=90_000)
    with pytest.raises(funding.FundingRequestBlocked,match="изменились"):
        funding.prepare_funding_request(**args)
    caps[0]=original
    cancelled=funding.cancel_funding_request(actor_id=1,request_id=request_id)
    assert cancelled["status"]=="cancelled" and cancelled["manual_provider_url"] is None
    assert funding.cancel_funding_request(actor_id=1,request_id=request_id)==cancelled
    assert funding.prepare_funding_request(**args)==cancelled
    assert funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=item["confirmation_token"])==cancelled
    assert current_budget_policy()==before
    assert [r["status"] for r in funding.read_funding_request_history(actor_id=1,request_id=request_id)]==["cancelled","validated"]
    second=funding.prepare_funding_request(**{**args,"idempotency_key":"new-after-cancel"})
    clock[0]+=timedelta(days=2)
    assert funding.cancel_funding_request(actor_id=1,request_id=second["request_id"])["status"]=="expired"
    assert funding.list_funding_requests(actor_id=1,limit=1)[0]["manual_provider_url"] is None


def test_funding_capability_read_failure_and_provider_reconcile_permission_drift(monkeypatch):
    args, clock, caps = _setup(monkeypatch)
    budget=current_budget_policy()
    original=caps[0]
    reader=lambda p,a: caps[0]
    def broken(*_):
        raise OSError("private provider error")
    monkeypatch.setattr(funding,"read_funding_account",broken)
    with pytest.raises(funding.FundingRequestBlocked,match="не подтверждены"):
        funding.prepare_funding_request(**args)
    monkeypatch.setattr(funding,"read_funding_account",reader)
    item=funding.prepare_funding_request(**args)
    request_id=item["request_id"]
    funding.confirm_funding_request(actor_id=1,request_id=request_id,confirmation_token=item["confirmation_token"])
    # The ad cabinet has no exact transaction contract: do not infer paid.
    caps[0]=replace(original,transactions_read_supported=False)
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *_: pytest.fail("unavailable transaction API called"))
    assert funding.verify_funding_request(actor_id=1,request_id=request_id)["status"]=="reconciliation_required"
    caps[0]=original
    monkeypatch.setattr(funding,"read_provider_funding_evidence",broken)
    assert funding.verify_funding_request(actor_id=1,request_id=request_id)["status"]=="reconciliation_required"
    active=True
    monkeypatch.setattr("services.admin.is_platform_admin",lambda uid: active and uid==1)
    proof=funding.FundingProviderEvidence(args["provider"],args["account_id"],request_id,args["amount_minor"],"RUB",
        "synthetic-proof","credited",clock[0],clock[0],"f"*64)
    def revoked(*_):
        nonlocal active
        active=False
        return proof
    monkeypatch.setattr(funding,"read_provider_funding_evidence",revoked)
    with pytest.raises(PermissionError):
        funding.verify_funding_request(actor_id=1,request_id=request_id)
    active=True
    assert funding.read_funding_request(actor_id=1,request_id=request_id)["status"]=="reconciliation_required"
    with db() as conn:
        row=conn.execute("SELECT external_transaction_digest,credited_at FROM growth_funding_requests WHERE request_id=?",(request_id,)).fetchone()
        assert tuple(row)==(None,None)
    assert current_budget_policy()==budget
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *_:proof)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(lambda _:funding.verify_funding_request(actor_id=1,request_id=request_id),range(2)))
    assert results[0]==results[1] and results[0]["status"]=="credited"
    assert sum(r["status"]=="credited" for r in funding.read_funding_request_history(actor_id=1,request_id=request_id))==1


def test_funding_capability_navigation_is_not_payment_permission():
    from services.growth_funding_account import official_cabinet_url
    for provider,account in (("telegram_ads","123"),("yandex_direct","bad account"),("vk_ads",None)):
        with pytest.raises(ValueError):
            read_funding_account(provider,account)
    with pytest.raises(ValueError):
        official_cabinet_url("max")
    assert official_cabinet_url("yandex_direct")=="https://direct.yandex.ru/"


def test_funding_history_ui_uses_actor_owned_record_and_not_raw_transaction(monkeypatch):
    from services import admin_growth_funding_ui as ui
    args,_,_=_setup(monkeypatch)
    item=funding.prepare_funding_request(**args)
    own=ui.read_funding_view(1)
    other=ui.read_funding_view(2)
    assert own["history"][0]["request_id"]==item["request_id"]
    assert other["history"]==[]
    view=ui.format_funding_view(own,include_urls=False)
    assert "yandex_direct · 50000 минимальных единиц RUB · validated" in view
    assert args["account_id"] not in view and item["confirmation_token"] not in view
    assert "Открыть официальный кабинет" not in view and not own["autotopup_enabled"]


def test_scheduled_expiry_is_bounded_durable_and_never_infers_payment(monkeypatch):
    args, clock, caps = _setup(monkeypatch)
    first = funding.prepare_funding_request(**args)
    second_args = {**args, "actor_id": 2, "idempotency_key": "second", "account_id": "synthetic-second"}
    caps[0] = replace(caps[0], account_id=second_args["account_id"])
    second = funding.prepare_funding_request(**second_args)
    funding.confirm_funding_request(actor_id=2, request_id=second["request_id"], confirmation_token=second["confirmation_token"])
    plan_args = {**args, "actor_id": 1, "idempotency_key": "local-plan", "account_id": "synthetic-plan"}
    monkeypatch.setattr(funding, "_planning_binding", lambda *a, **k: ("a"*64,"b"*64))
    plan = funding.prepare_funding_plan(**plan_args)
    # No provider capabilities, consent or transaction lookup may be invoked
    # by the local expiry sweep, even if roles were revoked while offline.
    monkeypatch.setattr(funding, "read_funding_account", lambda *_: pytest.fail("provider read during expiry"))
    monkeypatch.setattr(funding, "read_provider_funding_evidence", lambda *_: pytest.fail("payment read during expiry"))
    monkeypatch.setattr(funding, "_actor", lambda *_: pytest.fail("owner lookup during local state transition"))
    clock[0] += timedelta(minutes=16)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: funding.sweep_expired_funding_requests(limit=1), range(2)))
    assert sum(r["expired"] for r in results) == 2
    assert sum(r["reconciliation_required"] for r in results) == 0
    assert funding.sweep_expired_funding_requests() == {"expired": 0, "reconciliation_required": 0}
    with db() as conn:
        for local in (first, plan):
            history = conn.execute("SELECT status FROM growth_funding_request_history WHERE request_id=? ORDER BY version", (local["request_id"],)).fetchall()
            assert len(history) == 2 and history[-1]["status"] == "expired"
        assert conn.execute("SELECT status FROM growth_funding_requests WHERE request_id=?",(second["request_id"],)).fetchone()["status"] == "manual_provider_payment_required"
    clock[0] += timedelta(hours=25)
    # Reconciliation required is durable, not evidence that a transfer failed.
    assert funding.sweep_expired_funding_requests() == {"expired": 0, "reconciliation_required": 1}
    assert funding.sweep_expired_funding_requests() == {"expired": 0, "reconciliation_required": 0}
    with db() as conn:
        row=conn.execute("SELECT status,credited_at,external_transaction_digest,evidence_digest,version FROM growth_funding_requests WHERE request_id=?",(second["request_id"],)).fetchone()
        assert dict(row) == {"status":"reconciliation_required","credited_at":None,"external_transaction_digest":None,"evidence_digest":None,"version":3}
        history=conn.execute("SELECT status,reason FROM growth_funding_request_history WHERE request_id=? ORDER BY version",(second["request_id"],)).fetchall()
        assert [r["status"] for r in history] == ["validated","manual_provider_payment_required","reconciliation_required"]
        assert history[-1]["reason"] == "handoff_expired_payment_unknown"


def test_funding_attention_keyset_keeps_old_unresolved_and_foreign_cursor_hidden(monkeypatch):
    from services import admin_growth_funding_ui as ui
    args, clock, caps = _setup(monkeypatch)
    handoffs=[]
    def make(index, actor=1, cancel=False):
        clock[0] += timedelta(seconds=1)
        account=f"synthetic-attention-{index}-{uuid4().hex}"
        caps[0]=replace(caps[0],account_id=account,verified_at=clock[0])
        req=funding.prepare_funding_request(**{**args,"actor_id":actor,"account_id":account,"idempotency_key":f"attention-{index}"})
        if cancel:
            return funding.cancel_funding_request(actor_id=actor,request_id=req["request_id"])
        return funding.confirm_funding_request(actor_id=actor,request_id=req["request_id"],confirmation_token=req["confirmation_token"])
    handoffs=[make(i) for i in range(7)]
    foreign=make(8,actor=2)
    for i in range(10,22): make(i,cancel=True)
    assert all(row["status"]=="cancelled" for row in funding.list_funding_requests(actor_id=1,limit=10))
    clock[0] += timedelta(hours=25)
    monkeypatch.setattr(funding,"read_funding_account",lambda *_: pytest.fail("attention attempted provider read"))
    monkeypatch.setattr(funding,"read_provider_funding_evidence",lambda *_: pytest.fail("attention attempted payment read"))
    first=funding.read_funding_attention(actor_id=1,limit=3)
    assert first["count"]==7 and [r["request_id"] for r in first["items"]]==[r["request_id"] for r in handoffs[:3]]
    assert all(r["status"]=="reconciliation_required" and r["manual_provider_url"] is None for r in first["items"])
    middle=funding.read_funding_attention(actor_id=1,cursor=first["next_cursor"],limit=3)
    last=funding.read_funding_attention(actor_id=1,cursor=middle["next_cursor"],limit=3)
    assert [r["request_id"] for r in middle["items"]+last["items"]]==[r["request_id"] for r in handoffs[3:]]
    assert last["next_cursor"] is None
    rendered=ui.format_funding_attention(first)
    assert "/adfunding attention "+first["next_cursor"] in rendered
    assert "https://" not in rendered and foreign["request_id"] not in rendered
    with pytest.raises(funding.FundingRequestBlocked):
        funding.read_funding_attention(actor_id=1,cursor=foreign["request_id"])
    assert funding.read_funding_attention(actor_id=2)["count"]==1
    with pytest.raises(PermissionError): funding.read_funding_attention(actor_id=3)


def test_local_plan_validates_input_before_observation_or_persistence(monkeypatch):
    args, _, _ = _setup(monkeypatch)
    def unexpected(*_args, **_kwargs):
        pytest.fail("invalid plan must not reach account observation")
    monkeypatch.setattr(funding, "_planning_binding", unexpected)
    before = funding.list_funding_requests(actor_id=1)
    for invalid in (
        {"provider": "unknown"}, {"account_id": None}, {"account_id": "bad account"},
        {"amount_minor": True}, {"amount_minor": 0}, {"amount_minor": 10**14},
        {"currency": None}, {"currency": "rub"},
        {"idempotency_key": None}, {"idempotency_key": "bad key"},
    ):
        with pytest.raises(funding.FundingRequestBlocked, match="Некорректный локальный план"):
            funding.prepare_funding_plan(**{**args, **invalid})
    assert funding.list_funding_requests(actor_id=1) == before


def test_expired_local_plan_does_not_block_fresh_plan_or_cross_request_confirmation(monkeypatch):
    args, clock, caps = _setup(monkeypatch)
    policy = current_budget_policy()
    monkeypatch.setattr(funding, "_planning_binding", lambda *_a, **_k: ("a"*64, "b"*64))
    original = funding.prepare_funding_plan(**args)
    clock[0] += funding._MAX_CONFIRMATION_AGE + timedelta(seconds=1)
    _fresh = funding.prepare_funding_plan(**{**args, "idempotency_key": "fresh-plan"})
    assert _fresh["request_id"] != original["request_id"]
    assert funding.read_funding_request(actor_id=1, request_id=original["request_id"])["status"] == "expired"
    assert funding.cancel_funding_request(actor_id=1, request_id=_fresh["request_id"])["status"] == "cancelled"
    caps[0] = replace(caps[0], verified_at=clock[0])
    validated = funding.prepare_funding_request(**{**args, "idempotency_key": "validated-request"})
    with pytest.raises(funding.FundingRequestBlocked, match="Это не локальный план"):
        funding.confirm_funding_plan(actor_id=1, request_id=validated["request_id"],
                                     confirmation_token=validated["confirmation_token"])
    assert funding.read_funding_request(actor_id=1, request_id=validated["request_id"])["status"] == "validated"
    assert current_budget_policy() == policy
