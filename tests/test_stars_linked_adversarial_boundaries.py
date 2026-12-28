from __future__ import annotations

import pytest

from services.db import db
from services.payments import reconciliation, telegram_stars as stars, telegram_stars_refunds as refunds
from services.payments.stars_linked_payload import MAX_CANONICAL_ACCOUNT, MAX_TELEGRAM_PAYER, parse_linked_stars_payload
from services.premium_delivery import flush_premium_delivery_outbox
from services.premium_entitlements import claim_premium_delivery, pending_delivery, mark_delivery_sent
from services.practice_package_prices import telegram_stars_price
from services.practice_tokens import get_wallet
from test_stars_linked_v3_admission_and_recovery import RAW,CANON,CHARGE,_b36,_link,_pay,_payload


@pytest.mark.parametrize("reason", [
    "unicode","oversize","wrong-version","wrong-kind","missing-field","gift-extra",
    "payer-zero","payer-overflow","canonical-overflow","same-owner","payer-uppercase",
    "unknown-package","private-package","amount-zero","amount-leading-zero","amount-overflow","invalid-gift","bad-nonce",
])
def test_linked_reader_rejects_noncanonical_wire_and_preserves_exact_unbound_receipt(reason):
    fields = _payload().split(":")
    if reason=="unicode":
        fields[-1]="а"*24
    elif reason=="oversize":
        fields[-1]="a"*129
    elif reason=="wrong-version":
        fields[1]="v4"
    elif reason=="wrong-kind":
        fields[2]="x"
    elif reason=="missing-field":
        fields.pop()
    elif reason=="gift-extra":
        fields.insert(-1,"gift_bad")
    elif reason=="payer-zero":
        fields[3]="0"
    elif reason=="payer-overflow":
        fields[3]=_b36(MAX_TELEGRAM_PAYER+1)
    elif reason=="canonical-overflow":
        fields[4]=_b36(MAX_CANONICAL_ACCOUNT+1)
    elif reason=="same-owner":
        fields[4]=fields[3]
    elif reason=="payer-uppercase":
        fields[3]=fields[3].upper()
    elif reason=="unknown-package":
        fields[5]="absent_package"
    elif reason=="private-package":
        fields[5]="practice_20"
    elif reason=="amount-zero":
        fields[6]="0"
    elif reason=="amount-leading-zero":
        fields[6]="0"+fields[6]
    elif reason=="amount-overflow":
        fields[6]="100001"
    elif reason=="invalid-gift":
        fields[2]="g";fields.insert(-1,"gift_bad")
    elif reason=="bad-nonce":
        fields[-1]="z"*24
    payload=":".join(fields)
    with pytest.raises(ValueError):
        parse_linked_stars_payload(payload)
    _link()
    with pytest.raises(stars.StarsPaymentError):
        stars.record_successful_stars_payment(user_id=RAW,payload=payload,total_amount=telegram_stars_price("practice_start_7"),
                                             currency="XTR",telegram_charge_id=CHARGE)
    with db() as conn:
        row=conn.execute("SELECT user_id,telegram_payer_external_id,payload,processing_status FROM payments WHERE telegram_charge_id=?", (CHARGE,)).fetchone()
        assert tuple(row)==(None,RAW,payload,"action_required")
        assert conn.execute("SELECT COUNT(*) FROM payment_token_grants WHERE provider='telegram_stars' AND provider_payment_id=?", (CHARGE,)).fetchone()[0]==0
    assert get_wallet(CANON).available_tokens==get_wallet(RAW).available_tokens==0


@pytest.mark.parametrize("tamper", ["kind","key","stored-provider","stored-payment","missing-entitlement","owner"])
def test_premium_claim_rejects_inexact_pending_snapshot(tamper):
    _link()
    assert _pay(package="practice_antistress_60").completed
    item=pending_delivery(user_id=CANON)[0]
    with db() as conn:
        if tamper=="kind":
            conn.execute("UPDATE premium_delivery_outbox SET delivery_kind='not_a_premium_kind' WHERE id=?",(item["id"],))
        elif tamper=="key":
            conn.execute("UPDATE premium_delivery_outbox SET idempotency_key='forged-key' WHERE id=?",(item["id"],))
        elif tamper=="stored-provider":
            conn.execute("UPDATE premium_delivery_outbox SET provider='yookassa' WHERE id=?",(item["id"],))
        elif tamper=="stored-payment":
            conn.execute("UPDATE premium_delivery_outbox SET provider_payment_id='other-charge' WHERE id=?",(item["id"],))
        elif tamper=="missing-entitlement":
            conn.execute("UPDATE premium_entitlements SET status='cancelled' WHERE user_id=?",(CANON,))
        else:
            conn.execute("UPDATE premium_delivery_outbox SET user_id=? WHERE id=?",(RAW,item["id"]))
    assert claim_premium_delivery(item["id"]) is None
    with db() as conn:
        row=conn.execute("SELECT status,claim_token FROM premium_delivery_outbox WHERE id=?",(item["id"],)).fetchone()
        assert tuple(row)==("pending",None)


@pytest.mark.asyncio
async def test_real_premium_wrong_ack_is_unknown_and_never_automatically_retried_or_refunded():
    _link()
    assert _pay(package="practice_antistress_60").completed

    class WrongRecipientSender:
        calls=0
        async def send_text(self, external_user_id, text, **_kwargs):
            self.calls+=1
            return {"recipient":{"chat_type":"dialog","user_id":"wrong-recipient"},"body":{"mid":"synthetic"}}

    sender=WrongRecipientSender()
    first=await flush_premium_delivery_outbox(senders={"max":sender})
    assert sender.calls==1 and first.failed==1 and first.sent==0
    second=await flush_premium_delivery_outbox(senders={"max":sender})
    assert sender.calls==1 and second.sent==0
    with db() as conn:
        row=conn.execute("SELECT id,status,claim_token,receipt_digest FROM premium_delivery_outbox WHERE user_id=? AND platform='max'",(CANON,)).fetchone()
        assert row["status"]=="delivery_unknown" and row["claim_token"] and row["receipt_digest"] is None
    assert claim_premium_delivery(row["id"]) is None
    with pytest.raises(ValueError,match="premium_receipt_digest_invalid"):
        mark_delivery_sent(row["id"],claim_token=row["claim_token"],receipt_digest="invalid")
    assert not refunds.preview_stars_refund(CHARGE).refundable


def test_yookassa_ambiguous_exact_provider_scope_never_selects_arbitrary_bound_row():
    provider="same-bound-provider"
    with db() as conn:
        for i in (1,2):
            conn.execute("INSERT INTO payments(user_id,telegram_charge_id,provider_charge_id,payload,amount,currency,provider_status,processing_status) VALUES(?,?,?,?,?,?,?,?)",
                         (75000+i,f"legacy-yookassa-charge-{i}",provider,"yookassa:payment",10000,"RUB","succeeded","grant_pending"))
        before=[dict(r) for r in conn.execute("SELECT * FROM payments WHERE provider_charge_id=? ORDER BY id",(provider,)).fetchall()]
        with pytest.raises(reconciliation.YooKassaPaymentScopeConflict):
            reconciliation.read_yookassa_payment_row_in_conn(conn,provider,lock=True)
    result=reconciliation.record_yookassa_webhook({"event":"payment.succeeded","object":{"id":provider,"status":"succeeded","amount":{"value":"100.00","currency":"RUB"},"metadata":{"user_id":"75001","kind":"payment"}}})
    assert not result.ok and result.problem=="payment_scope_conflict"
    with db() as conn:
        assert [dict(r) for r in conn.execute("SELECT * FROM payments WHERE provider_charge_id=? ORDER BY id",(provider,)).fetchall()]==before
