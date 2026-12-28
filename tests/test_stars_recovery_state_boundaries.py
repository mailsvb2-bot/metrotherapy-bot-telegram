from __future__ import annotations

import sqlite3

import pytest

from services.db import db
from services.engine_state import payment_runtime_floor_required
from services.migrations import premium_delivery_claim_v2 as premium_migration
from services.payments import telegram_stars as stars,telegram_stars_refunds as refunds
from services.premium_entitlements import claim_premium_delivery, pending_delivery, mark_delivery_failed
from services.premium_delivery import MemorySender,flush_premium_delivery_outbox
from services.practice_package_prices import telegram_stars_price
from services.practice_tokens import get_wallet
from test_stars_linked_v3_admission_and_recovery import RAW,CANON,CHARGE,_link,_pay


@pytest.mark.parametrize("old_state", ["prepared","preparing","unexpected-column","missing-id"])
def test_claim_migration_rejects_old_ambiguous_refunds_or_unexpected_outbox_shape(old_state):
    # Actual migration SQL on a disposable pre-v2 schema, not a cursor mock.
    conn=sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE payments (telegram_charge_id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE telegram_stars_refunds (status TEXT)")
        if old_state in {"prepared","preparing"}:
            conn.execute("INSERT INTO telegram_stars_refunds VALUES(?)",(old_state,))
        columns="id INTEGER,user_id INTEGER,idempotency_key TEXT,status TEXT"
        if old_state=="unexpected-column":
            columns+=",claim_token TEXT"
        elif old_state=="missing-id":
            columns=columns.replace("id INTEGER,","",1)
        conn.execute(f"CREATE TABLE premium_delivery_outbox({columns})")
        before=[tuple(r) for r in conn.execute("PRAGMA table_info(premium_delivery_outbox)").fetchall()]
        with pytest.raises(RuntimeError, match="old_stars_refund_requires_recovery" if old_state in {"prepared","preparing"} else "unexpected_outbox_shape"):
            premium_migration.apply(conn)
        after=[tuple(r) for r in conn.execute("PRAGMA table_info(premium_delivery_outbox)").fetchall()]
        assert before==after
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE name=?",(premium_migration.NAME,)).fetchone()[0]==0
    finally:
        conn.close()


@pytest.mark.parametrize("amount,currency", [(0,"XTR"),(-1,"XTR"),(1900,"RUB")])
def test_unbound_nonrefundable_charge_never_admits_provider_attempt(amount,currency):
    with pytest.raises(stars.StarsPaymentError):
        stars.record_successful_stars_payment(user_id=RAW,payload="unknown",total_amount=amount,currency=currency,
                                             telegram_charge_id=CHARGE)
    plan=refunds.preview_stars_refund(CHARGE)
    assert not plan.refundable
    with pytest.raises(refunds.StarsRefundError):
        refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    with db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM telegram_stars_refunds WHERE telegram_charge_id=?",(CHARGE,)).fetchone()[0]==0


def test_refund_unknown_row_fallback_without_monotonic_marker():
    payload=stars.build_stars_payload(buyer_user_id=RAW,package_id="practice_start_7")
    assert _pay(payload).completed
    p=refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    refunds.claim_stars_refund_attempt(CHARGE,attempt=p.attempt)
    refunds.mark_stars_refund_provider_unknown(CHARGE,attempt=p.attempt,error="synthetic_lost_ack")
    with db() as conn:
        conn.execute("DELETE FROM engine_state WHERE key='payment_runtime_floor_v2'")
        assert payment_runtime_floor_required(conn)


@pytest.mark.asyncio
async def test_sent_premium_receipt_fallback_without_monotonic_marker():
    payload=stars.build_stars_payload(buyer_user_id=RAW,package_id="practice_antistress_60")
    assert _pay(payload,package="practice_antistress_60").completed
    sender=MemorySender("telegram")
    result=await flush_premium_delivery_outbox(senders={"telegram":sender})
    assert result.sent==1 and len(sender.messages)==1
    with db() as conn:
        conn.execute("DELETE FROM engine_state WHERE key='payment_runtime_floor_v2'")
        assert payment_runtime_floor_required(conn)
        row=conn.execute("SELECT status,claim_token,receipt_digest FROM premium_delivery_outbox WHERE user_id=?",(RAW,)).fetchone()
        assert row["status"]=="sent" and row["claim_token"] and row["receipt_digest"]


def test_claimed_premium_loses_current_entitlement_before_egress():
    from services.premium_entitlements import premium_delivery_claim_current
    _link();assert _pay(package="practice_antistress_60").completed
    item=pending_delivery(user_id=CANON)[0]
    claimed=claim_premium_delivery(item["id"]);assert claimed
    with db() as conn:
        conn.execute("UPDATE premium_entitlements SET status='cancelled' WHERE user_id=?",(CANON,))
    assert not premium_delivery_claim_current(item["id"],claimed["claim_token"])
    assert mark_delivery_failed(item["id"],"synthetic_preflight",claim_token=claimed["claim_token"],external_attempted=False)
    assert claim_premium_delivery(item["id"]) is None


def test_payment_admitted_then_canonical_account_retires_before_grant_fails_closed(monkeypatch):
    _link()
    original=stars.grant_tokens_for_payment
    with monkeypatch.context() as m:
        def retire_before_grant(**kwargs):
            with db() as conn:
                conn.execute("UPDATE accounts SET status='retired' WHERE account_id=?",(CANON,))
            return original(**kwargs)
        m.setattr(stars,"grant_tokens_for_payment",retire_before_grant)
        with pytest.raises(stars.StarsPaymentError,match="post_payment_processing_failed"):
            _pay()
    with db() as conn:
        receipt=conn.execute("SELECT user_id,telegram_payer_external_id,processing_status,side_effects_done_at_utc FROM payments WHERE telegram_charge_id=?",(CHARGE,)).fetchone()
        assert tuple(receipt[key] for key in ("user_id","telegram_payer_external_id","processing_status","side_effects_done_at_utc"))==(CANON,RAW,"action_required",None)
        assert conn.execute("SELECT status FROM accounts WHERE account_id=?",(CANON,)).fetchone()[0]=="retired"
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?",(CHARGE,)).fetchone()[0]==0
    assert get_wallet(RAW).available_tokens==0



def test_concurrent_refund_call_claim_is_exclusive_with_unknown_outcome():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _link();assert _pay().completed
    prepared=refunds.prepare_stars_refund(CHARGE,requested_by=900001)
    barrier=Barrier(2)
    def attempt(_index):
        barrier.wait(timeout=10)
        try:
            return refunds.claim_stars_refund_attempt(CHARGE,attempt=prepared.attempt)
        except refunds.StarsRefundError as exc:
            assert str(exc)=="stars_refund_provider_attempt_unavailable"
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(attempt,range(2)))
    assert sum(result is not None for result in results)==1
    assert refunds.preview_stars_refund(CHARGE).status=="provider_inflight"
    refunds.mark_stars_refund_provider_unknown(CHARGE,attempt=prepared.attempt,error="synthetic_lost_ack")
    assert refunds.preview_stars_refund(CHARGE).status=="provider_unknown"
    assert get_wallet(CANON).available_tokens==0
    assert payment_runtime_floor_required_in_test()


def payment_runtime_floor_required_in_test():
    with db() as conn:return payment_runtime_floor_required(conn)


@pytest.mark.parametrize("_iteration", range(3))
def test_concurrent_premium_claim_or_refund_is_exclusive(_iteration):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from services.premium_entitlements import premium_delivery_claim_current

    _link();assert _pay(package="practice_antistress_60").completed
    item=pending_delivery(user_id=CANON)[0]
    barrier=Barrier(2)
    def claim():
        barrier.wait(timeout=10)
        return claim_premium_delivery(item["id"])
    def prepare():
        barrier.wait(timeout=10)
        try:
            return refunds.prepare_stars_refund(CHARGE,requested_by=900001)
        except refunds.StarsRefundError as exc:
            assert str(exc)=="premium_delivery_unconfirmed"
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        a,b=pool.submit(claim),pool.submit(prepare)
        claimed,prepared=a.result(timeout=30),b.result(timeout=30)
    assert (claimed is not None) != (prepared is not None)
    if claimed:
        assert premium_delivery_claim_current(item["id"],claimed["claim_token"])
        assert not refunds.preview_stars_refund(CHARGE).refundable
    else:
        assert prepared.status=="prepared" and claim_premium_delivery(item["id"]) is None
