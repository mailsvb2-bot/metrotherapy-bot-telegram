from services.db import db
from services.growth_unit_economics import payment_kind_in_conn, read_commercial_economics_in_conn
from services.gift_claims import claim_gift_token, create_gift_checkout_token
from services.payments.reconciliation import record_yookassa_webhook
from services.payments.telegram_stars import build_stars_payload, record_successful_stars_payment
from services.payments.telegram_stars_refunds import complete_stars_refund, mark_stars_refund_provider_succeeded, prepare_stars_refund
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
    mark_stars_refund_provider_succeeded('economics-stars')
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
