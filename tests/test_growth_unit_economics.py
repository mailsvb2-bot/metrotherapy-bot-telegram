from services.db import db
from services.growth_unit_economics import payment_kind_in_conn, read_commercial_economics_in_conn
from services.gift_claims import claim_gift_token, create_gift_checkout_token
from services.payments.reconciliation import record_yookassa_webhook
from services.payments.telegram_stars import build_stars_payload, record_successful_stars_payment
from services.payments.telegram_stars_refunds import claim_stars_refund_attempt, complete_stars_refund, mark_stars_refund_provider_succeeded, prepare_stars_refund, preview_stars_refund
from services.payments.yookassa_refunds import record_yookassa_refund
from services.practice_package_prices import telegram_stars_price


def _pay(payment_id, user_id, gift_token=''):
    return record_yookassa_webhook({'event':'payment.succeeded','object':{'id':payment_id,'status':'succeeded',
        'amount':{'value':'2499.00','currency':'RUB'},'metadata':{'project':'metrotherapy','kind':'tokens',
        'user_id':str(user_id),'external_user_id':str(user_id),'source':'telegram','package_id':'practice_start_7','gift_token':gift_token}}})


def _refund(payment_id, refund_id, amount):
    return record_yookassa_refund({'event':'refund.succeeded','object':{'id':refund_id,'status':'succeeded',
        'payment_id':payment_id,'amount':{'value':amount,'currency':'RUB'}}})


def test_purchase_refund_and_currency_projection_uses_canonical_lifecycle():
    user_id = 885120
    assert _pay('economics-one', user_id).side_effects_done
    with db() as conn:
        assert payment_kind_in_conn(conn, user_id=user_id, provider='yookassa', payment_id='economics-one') == 'first_purchase'
        conn.execute("UPDATE payments SET created_at='2025-01-01T00:00:00+00:00', side_effects_done_at_utc='2025-01-01T00:00:00+00:00' WHERE provider_charge_id='economics-one'")
    assert _pay('economics-two', user_id).side_effects_done
    assert _pay('economics-two', user_id).side_effects_done
    token = create_gift_checkout_token(buyer_user_id=user_id, package_id='practice_start_7', source_platform='telegram')
    assert _pay('economics-gift', user_id, token).side_effects_done
    assert claim_gift_token(gift_token=token, recipient_user_id=885122, platform='telegram').ok
    assert _refund('economics-one', 'economics-refund-1', '499.00').ok
    assert _refund('economics-one', 'economics-refund-2', '2000.00').ok
    assert _refund('economics-one', 'economics-refund-2', '2000.00').ok
    stars_price = telegram_stars_price('practice_start_7')
    assert record_successful_stars_payment(user_id=885121, payload=build_stars_payload(buyer_user_id=885121, package_id='practice_start_7'), total_amount=stars_price, currency='XTR', telegram_charge_id='economics-stars').completed
    with db() as conn:
        result = read_commercial_economics_in_conn(conn)
    assert result['evidence_available']
    rub = result['currencies']['RUB']
    assert rub['gross_captured_minor'] == 3*249900
    assert rub['confirmed_refund_minor'] == 249900
    assert rub['net_receipts_before_fees_minor'] == 2*249900
    assert rub['purchase_kinds']['gift_paid'] == 1
    assert rub['purchase_kinds']['repeat_package_purchase'] == 1
    assert rub['subscription_renewals'] is None
    assert rub['cac_minor'] is None and rub['profit_minor'] is None
    xtr = result['currencies']['XTR']
    assert xtr['gross_captured_minor'] == stars_price
    assert xtr['net_receipts_before_fees_minor'] == stars_price
    assert xtr['purchase_kinds']['first_purchase'] == 1

    prepare_stars_refund('economics-stars', requested_by=900001)
    provider_claim = claim_stars_refund_attempt('economics-stars', attempt=preview_stars_refund('economics-stars').attempt)
    mark_stars_refund_provider_succeeded('economics-stars', attempt=provider_claim.attempt)
    complete_stars_refund('economics-stars')
    with db() as conn:
        after = read_commercial_economics_in_conn(conn)['currencies']['XTR']
    assert after['gross_captured_minor'] == stars_price
    assert after['confirmed_refund_minor'] == stars_price
    assert after['net_receipts_before_fees_minor'] == 0


def test_complete_unit_economics_distinguishes_contribution_from_profit_and_missing_facts():
    import pytest
    from services.growth_unit_economics import calculate_unit_economics

    facts = calculate_unit_economics(currency="RUB", gross_revenue=10000, refunds=1000,
                                    payment_fees=500, variable_costs=1000, ad_spend=2000, new_customers=2)
    assert facts == {"net_receipts_before_fees_minor": 9000, "contribution_after_ads_minor": 5500,
                     "cac_minor": "1000.0000", "roas": "4.5000", "romi": "2.7500", "profit_minor": None}
    missing = calculate_unit_economics(currency="RUB", gross_revenue=10000, refunds=1000)
    assert missing["net_receipts_before_fees_minor"] == 9000 and missing["contribution_after_ads_minor"] is None
    assert missing["cac_minor"] is None and missing["romi"] is None
    with pytest.raises(ValueError, match="xtr"):
        calculate_unit_economics(currency="XTR", gross_revenue=1000, refunds=0, ad_spend=10)
    with pytest.raises(ValueError, match="refunds"):
        calculate_unit_economics(currency="RUB", gross_revenue=100, refunds=101)


def _date_payment(payment_id, at, *, provider="yookassa"):
    # The canonical writer already created payment + entitlement facts here.
    # Place those isolated facts on controlled historical timestamps.
    with db() as conn:
        field = "provider_charge_id" if provider == "yookassa" else "telegram_charge_id"
        conn.execute(f"UPDATE payments SET created_at=?,granted_at_utc=?,side_effects_done_at_utc=? WHERE {field}=?",
                     (at, at, at, payment_id))
        conn.execute("UPDATE gift_claims SET paid_at=? WHERE provider=? AND provider_payment_id=?", (at, provider, payment_id))


def _pay_stars(payment_id, buyer):
    return record_successful_stars_payment(
        user_id=buyer, payload=build_stars_payload(buyer_user_id=buyer, package_id="practice_start_7"),
        total_amount=telegram_stars_price("practice_start_7"), currency="XTR", telegram_charge_id=payment_id)


def test_ltv_mature_cohorts_half_open_cross_currency_and_gift_refund_restatement():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc).replace(microsecond=0)
    first = now - timedelta(days=190)
    second = now - timedelta(days=45)
    third = now - timedelta(days=3)
    iso = lambda x: x.isoformat()
    buyer_a, buyer_b, buyer_c, beneficiary = 885500, 885501, 885502, 885503
    assert _pay("ltv-a1", buyer_a).side_effects_done
    _date_payment("ltv-a1", iso(first))
    assert _pay("ltv-a2", buyer_a).side_effects_done
    _date_payment("ltv-a2", iso(first + timedelta(days=7)))  # exactly at boundary
    token = create_gift_checkout_token(buyer_user_id=buyer_b, package_id="practice_start_7", source_platform="telegram")
    assert _pay("ltv-gift", buyer_b, token).side_effects_done
    _date_payment("ltv-gift", iso(second))
    assert claim_gift_token(gift_token=token, recipient_user_id=beneficiary, platform="telegram").ok
    assert _pay_stars("ltv-stars-b", buyer_b).completed
    _date_payment("ltv-stars-b", iso(second + timedelta(days=9)), provider="telegram_stars")
    assert _pay("ltv-c1", buyer_c).side_effects_done
    _date_payment("ltv-c1", iso(third))
    # Late confirmed partial refund restates the original first-window receipt.
    assert _refund("ltv-a1", "ltv-a-refund", "499.00").ok
    assert _refund("ltv-a1", "ltv-a-refund", "499.00").ok
    with db() as conn:
        result = read_commercial_economics_in_conn(conn)
    rub, xtr = result["currencies"]["RUB"], result["currencies"]["XTR"]
    assert rub["ltv_minor"]["7"] == "224950.0000"  # two mature buyers (200000 + 249900)/2
    assert rub["ltv_minor"]["14"] == "349900.0000"  # repeat at day 7 included
    assert rub["ltv_minor"]["30"] == rub["ltv_minor"]["14"]
    assert rub["ltv_minor"]["60"] == rub["ltv_minor"]["90"] == rub["ltv_minor"]["180"] == "449900.0000"
    assert xtr["ltv_minor"]["7"] == "0.0000"  # independent currencies with the same denominator
    from decimal import Decimal
    assert xtr["ltv_minor"]["14"] == str((Decimal(telegram_stars_price("practice_start_7")) / 2).quantize(Decimal("0.0001")))
    assert rub["ltv_evidence"]["7"] == {"status": "verified", "reason": "verified_observed_buyer_cohort",
                                       "mature_buyers": 2, "immature_buyers": 1, "ambiguous_buyers": 0,
                                       "net_receipts_before_fees_minor": 449900}
    assert rub["ltv_evidence"]["60"]["mature_buyers"] == 1
    assert rub["ltv_evidence"]["60"]["immature_buyers"] == 2
    assert rub["profit_minor"] is None and xtr["profit_minor"] is None
    with db() as conn:
        recent = read_commercial_economics_in_conn(conn, start=iso(now-timedelta(days=60)))
        gift_recipient = read_commercial_economics_in_conn(conn, user_id=beneficiary)
    assert recent["currencies"]["RUB"]["ltv_minor"]["7"] == "249900.0000"
    assert recent["currencies"]["RUB"]["ltv_evidence"]["60"]["status"] == "not_mature"
    assert gift_recipient["currencies"]["RUB"]["ltv_evidence"]["7"]["status"] == "no_eligible_buyers"


def test_ltv_refund_ambiguity_blocks_currency_and_later_stars_refund_zero_is_real():
    from datetime import datetime, timedelta, timezone
    day = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    buyer = 885510
    assert _pay("ltv-rub-unknown", buyer).side_effects_done
    _date_payment("ltv-rub-unknown", day)
    assert _pay_stars("ltv-xtr-refund", buyer).completed
    _date_payment("ltv-xtr-refund", day, provider="telegram_stars")
    assert _refund("ltv-rub-unknown", "ltv-rub-refund", "499.00").ok
    with db() as conn:
        # A foreign refund row cannot become zero or another payer's receipt.
        conn.execute("UPDATE yookassa_refunds SET user_id=? WHERE refund_id=?", (buyer+1, "ltv-rub-refund"))
    prepare_stars_refund("ltv-xtr-refund", requested_by=900001)
    provider_claim = claim_stars_refund_attempt("ltv-xtr-refund", attempt=preview_stars_refund("ltv-xtr-refund").attempt)
    mark_stars_refund_provider_succeeded("ltv-xtr-refund", attempt=provider_claim.attempt)
    complete_stars_refund("ltv-xtr-refund")
    with db() as conn:
        result = read_commercial_economics_in_conn(conn)
    rub, xtr = result["currencies"]["RUB"], result["currencies"]["XTR"]
    assert rub["ltv_minor"]["7"] is None
    assert rub["ltv_evidence"]["7"]["status"] == "missing_evidence"
    assert rub["ltv_evidence"]["7"]["ambiguous_buyers"] == 1
    assert xtr["ltv_minor"]["7"] == "0.0000" and xtr["ltv_evidence"]["7"]["status"] == "verified"
    assert xtr["ltv_evidence"]["60"]["status"] == "not_mature"


def test_ltv_missing_history_no_first_purchase_fiction_and_no_read_mutation():
    from datetime import datetime, timedelta, timezone
    day = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat()
    buyer = 885520
    assert _pay("ltv-main", buyer).side_effects_done
    _date_payment("ltv-main", day)
    with db() as conn:
        # Existing pre-migration wallet lots have no payment provenance.
        conn.execute("""INSERT INTO practice_token_lots(lot_key,user_id,provider,provider_payment_id,package_id,
                       granted_tokens,available_tokens) VALUES(?,?,?,?,?,?,?)""",
                     ("legacy-fixture", buyer, "legacy", "", "", 1, 1))
        count = conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0]
        result = read_commercial_economics_in_conn(conn)
        assert conn.execute("SELECT COUNT(*) FROM payments").fetchone()[0] == count
    for bucket in result["currencies"].values():
        assert bucket["ltv_minor"]["7"] is None
        assert bucket["ltv_evidence"]["7"]["reason"] == "cohort_purchase_history_unverified"
        assert bucket["ltv_evidence"]["7"]["ambiguous_buyers"] == 1
    with db() as conn:
        conn.execute("DELETE FROM practice_token_lots WHERE lot_key='legacy-fixture'")
        conn.execute("UPDATE payments SET granted_at_utc=NULL WHERE provider_charge_id='ltv-main'")
        result = read_commercial_economics_in_conn(conn)
    assert result["currencies"]["RUB"]["ltv_minor"]["7"] is None


def test_ltv_empty_schema_invalid_start_and_unknown_identity_merge():
    import sqlite3
    from datetime import datetime, timedelta, timezone
    with sqlite3.connect(":memory:") as conn:
        missing = read_commercial_economics_in_conn(conn)
    assert not missing["evidence_available"]
    assert missing["currencies"]["XTR"]["ltv_evidence"]["7"]["status"] == "missing_evidence"
    buyer = 885530
    assert _pay("ltv-identity", buyer).side_effects_done
    _date_payment("ltv-identity", (datetime.now(timezone.utc) - timedelta(days=20)).isoformat())
    with db() as conn:
        assert not read_commercial_economics_in_conn(conn, start="invalid")["evidence_available"]
        conn.execute("""INSERT INTO account_merge_log(target_account_id,source_account_id,mode,status,created_at)
                        VALUES(?,?,?,?,?)""", (buyer, buyer+1, "test", "applied", datetime.now(timezone.utc).isoformat()))
        result = read_commercial_economics_in_conn(conn)
    assert result["currencies"]["RUB"]["ltv_evidence"]["7"]["reason"] == "cohort_purchase_history_unverified"


def test_ltv_refuses_synthetic_scope_and_malformed_ledger_timestamps():
    from datetime import datetime, timedelta, timezone
    from services.probe_ledger import SYNTHETIC_USER_ID_MIN

    buyer = 885540
    assert _pay("ltv-malformed", buyer).side_effects_done
    _date_payment("ltv-malformed", (datetime.now(timezone.utc)-timedelta(days=9)).isoformat())
    with db() as conn:
        probe = read_commercial_economics_in_conn(conn, user_id=SYNTHETIC_USER_ID_MIN)
        assert not probe["evidence_available"] and probe["currencies"]["RUB"]["ltv_evidence"]["7"]["reason"] == "synthetic_user_excluded"
        for invalid in ("2025-01-01", "not-a-timestamp", "9999-12-31T23:59:59-23:59"):
            conn.execute("UPDATE payments SET side_effects_done_at_utc=? WHERE provider_charge_id='ltv-malformed'", (invalid,))
            assert read_commercial_economics_in_conn(conn)["currencies"]["RUB"]["ltv_minor"]["7"] is None


def test_real_gift_payment_claim_refund_ltv_uses_shared_cross_engine_contract():
    from scripts.postgres_ci_smoke import _exercise_gift_payment_claim_and_refund_ltv

    _exercise_gift_payment_claim_and_refund_ltv()
