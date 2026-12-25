"""Read-only commercial facts from the canonical payment and refund ledgers.

Never substitutes an invoice, entitlement, advertising estimate or a gift claim
for captured money. Currency units remain distinct; unmeasured inputs are null.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN

_CURRENCIES = ('RUB', 'XTR')
_CAPTURED = frozenset({'succeeded', 'paid', 'success', 'captured', 'refunded'})
_EXCLUDED = frozenset({'canceled', 'cancelled', 'failed', 'waiting_for_capture', 'pending', 'created', 'expired'})
_REQUIRED = ('payments', 'gift_claims', 'practice_token_lots', 'yookassa_refunds', 'telegram_stars_refunds')


def _timestamp(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    except (TypeError, ValueError):
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _base_rows(conn: Any, user_id: int | None = None) -> list[dict[str, Any]] | None:
    # Detect older schemas without triggering a failed PostgreSQL transaction.
    for table in _REQUIRED:
        if not conn.execute(f'PRAGMA table_info({table})').fetchall():  # nosec B608 - fixed identifiers
            return None
    cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(payments)').fetchall()}
    if not {'processing_status', 'side_effects_done_at_utc', 'granted_at_utc', 'provider_status', 'problem'} <= cols:
        return None
    query = """
        WITH facts AS (
            SELECT p.id,p.user_id,p.amount,p.currency,p.telegram_charge_id,p.provider_charge_id,
                   p.provider_status,p.processing_status,p.created_at,p.granted_at_utc,p.side_effects_done_at_utc,p.problem,
                   CASE WHEN p.telegram_charge_id='yookassa:' || p.provider_charge_id
                                AND UPPER(p.currency)='RUB' THEN 'yookassa'
                             WHEN UPPER(p.currency)='XTR' AND p.telegram_charge_id NOT LIKE ?
                                THEN 'telegram_stars' ELSE '' END AS provider,
                   CASE WHEN p.telegram_charge_id='yookassa:' || p.provider_charge_id
                        THEN p.provider_charge_id ELSE p.telegram_charge_id END AS purchase_id
            FROM payments p
            WHERE (?=0 AND p.user_id NOT BETWEEN ? AND ?) OR (?=1 AND p.user_id=?)
        )
        SELECT f.*,
            EXISTS(SELECT 1 FROM gift_claims g WHERE g.provider=f.provider AND g.provider_payment_id=f.purchase_id
                    AND g.buyer_user_id=f.user_id AND COALESCE(g.paid_at,'')<>'') AS gift,
            EXISTS(SELECT 1 FROM practice_token_lots l WHERE l.provider=f.provider AND l.provider_payment_id=f.purchase_id
                    AND l.user_id=f.user_id AND l.granted_tokens>0) AS own_package,
            (SELECT COALESCE(SUM(r.amount_minor),0) FROM yookassa_refunds r WHERE f.provider='yookassa'
                    AND r.payment_id=f.purchase_id AND r.user_id=f.user_id AND r.currency='RUB'
                    AND r.payment_amount_minor=f.amount AND r.amount_minor>0
                    AND r.status IN ('completed','partial_recorded') AND COALESCE(r.processed_at,'')<>'') AS rub_refunded,
            (SELECT COUNT(*) FROM yookassa_refunds r WHERE f.provider='yookassa' AND r.payment_id=f.purchase_id
                    AND NOT (r.user_id=f.user_id AND r.currency='RUB' AND r.payment_amount_minor=f.amount
                    AND r.amount_minor>0 AND r.status IN ('completed','partial_recorded') AND COALESCE(r.processed_at,'')<>'')) AS rub_refund_unresolved,
            EXISTS(SELECT 1 FROM telegram_stars_refunds r WHERE f.provider='telegram_stars'
                    AND r.telegram_charge_id=f.purchase_id AND r.payment_user_id=f.user_id
                    AND r.status IN ('provider_refunded','completed') AND COALESCE(r.provider_refunded_at,'')<>'') AS stars_refunded,
            EXISTS(SELECT 1 FROM telegram_stars_refunds r WHERE f.provider='telegram_stars' AND r.telegram_charge_id=f.purchase_id
                    AND NOT (r.payment_user_id=f.user_id AND r.status IN ('provider_refunded','completed')
                    AND COALESCE(r.provider_refunded_at,'')<>'')) AS stars_refund_unresolved
        FROM facts f ORDER BY f.id ASC
    """
    return [dict(row) for row in conn.execute(query, ("yookassa:%", int(user_id is not None), SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX, int(user_id is not None), user_id or 0)).fetchall()]


def _classified(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captured = []
    for row in rows:
        status = str(row.get('provider_status') or '').lower()
        if status in _EXCLUDED:
            continue
        row['captured'] = (status in _CAPTURED and row.get('provider') in {'yookassa','telegram_stars'}
                           and int(row.get('amount') or 0) > 0 and bool(row.get('purchase_id')))
        row['date'] = _timestamp(row.get('side_effects_done_at_utc'))
        row['fulfilled'] = bool(row.get('side_effects_done_at_utc')) and (
            str(row.get('processing_status')) == 'side_effects_done' and not row.get('problem')
            or str(row.get('processing_status')).startswith('refund') and bool(row.get('granted_at_utc'))
        )
        captured.append(row)
    # Compare immutable completion times, not initial pending receipt dates
    # or refund/reconciliation update times. Walk each buyer's sorted history
    # once; a large repeat-customer history must not cause quadratic scans.
    from itertools import groupby

    history: dict[int, list[dict[str, Any]]] = {}
    for row in captured:
        row['purchase_kind'] = 'gift_paid' if row['gift'] and row['captured'] and row['fulfilled'] else 'purchase_kind_unknown'
        if not row['gift']:
            history.setdefault(int(row['user_id']), []).append(row)
    for purchases in history.values():
        dated = sorted((row for row in purchases if row['date'] is not None), key=lambda row: row['date'])
        earlier = 0
        ambiguous = len(dated) != len(purchases)
        for _, group in groupby(dated, key=lambda row: row['date']):
            simultaneous = list(group)
            for row in simultaneous:
                if row['captured'] and row['fulfilled'] and row['own_package'] and not ambiguous and len(simultaneous) == 1:
                    row['purchase_kind'] = 'repeat_package_purchase' if earlier else 'first_purchase'
            earlier += len(simultaneous)
            ambiguous |= any(not (row['captured'] and row['fulfilled'] and row['own_package']) for row in simultaneous)
    return captured


def payment_kind_in_conn(conn: Any, *, user_id: int, provider: str, payment_id: str) -> str:
    rows = _base_rows(conn, user_id)
    if rows is not None:
        for row in _classified(rows):
            if row['provider'] == provider and row['purchase_id'] == payment_id:
                return str(row['purchase_kind'])
    return 'purchase_kind_unknown'


def payment_kind_safe(*, user_id: int, provider: str, payment_id: str) -> str:
    """Best-effort annotation of an existing idempotent conversion, never a second write."""
    import sqlite3

    from services.db import db

    try:
        with db() as conn:
            return payment_kind_in_conn(conn, user_id=user_id, provider=provider, payment_id=payment_id)
    except (sqlite3.Error, OSError):
        return 'purchase_kind_unknown'


def calculate_unit_economics(*, currency: str, gross_revenue: int | None, refunds: int | None,
                             payment_fees: int | None = None, variable_costs: int | None = None,
                             ad_spend: int | None = None, new_customers: int | None = None) -> dict[str, Any]:
    """Compute from already verified, matched facts. Never turn unknown into zero.

    Values are integer RUB minor units (XTR separately for net receipts);
    ratio strings are deterministic decimals. Contribution is not net profit.
    """
    from decimal import Decimal

    supplied = (gross_revenue, refunds, payment_fees, variable_costs, ad_spend, new_customers)
    if currency not in _CURRENCIES or any(value is not None and (type(value) is not int or value < 0) for value in supplied):
        raise ValueError("invalid_verified_economics_inputs")
    net = None if gross_revenue is None or refunds is None else gross_revenue - refunds
    if net is not None and net < 0:
        raise ValueError("refunds_exceed_matched_capture")
    if currency != "RUB" and any(value is not None for value in (payment_fees, variable_costs, ad_spend, new_customers)):
        raise ValueError("xtr_commercial_cost_currency_not_verified")

    def ratio(numerator: int | None, denominator: int | None) -> str | None:
        return (None if numerator is None or denominator is None or denominator <= 0
                else str((Decimal(numerator) / Decimal(denominator)).quantize(Decimal("0.0001"))))

    contribution = (None if net is None or payment_fees is None or variable_costs is None or ad_spend is None
                    else net - payment_fees - variable_costs - ad_spend)
    return {"net_receipts_before_fees_minor": net, "contribution_after_ads_minor": contribution,
            "cac_minor": ratio(ad_spend, new_customers), "roas": ratio(net, ad_spend),
            "romi": ratio(contribution, ad_spend), "profit_minor": None}


def _blank() -> dict[str, Any]:
    return {
        'gross_captured_minor': 0, 'confirmed_refund_minor': 0, 'net_receipts_before_fees_minor': None,
        'captured_count': 0, 'unverified_count': 0, 'unresolved_refund_count': 0,
        'purchase_kinds': {'first_purchase': 0, 'repeat_package_purchase': 0, 'gift_paid': 0,
                           'purchase_kind_unknown': 0},
        'subscription_renewals': None, 'subscription_reactivations': None,
        'ad_spend_minor': None, 'provider_fees_minor': None, 'cost_minor': None,
        'profit_minor': None, 'contribution_after_ads_minor': None, 'cac_minor': None, 'cpa_minor': None, 'romi': None, 'roas': None,
        'ltv_minor': {str(days): None for days in (7, 14, 30, 60, 90, 180)},
    }


def read_commercial_economics_in_conn(conn: Any, *, start: str | None = None, user_id: int | None = None) -> dict[str, Any]:
    rows = _base_rows(conn, user_id)
    period_start = _timestamp(start) if start else None
    totals = {currency: _blank() for currency in _CURRENCIES}
    evidence = rows is not None and (not start or period_start is not None)
    if evidence:
        for row in _classified(rows or []):
            if period_start and row['date'] is not None and row['date'] < period_start:
                continue
            currency = str(row['currency']).upper()
            if currency not in totals:
                continue
            bucket = totals[currency]
            if not row['captured'] or (period_start is not None and row['date'] is None):
                bucket['unverified_count'] += 1
                continue
            amount = int(row['amount'])
            bucket['gross_captured_minor'] += amount
            bucket['captured_count'] += 1
            bucket['purchase_kinds'][row['purchase_kind']] += 1
            refunded = int(row['rub_refunded']) if currency == 'RUB' else amount * int(row['stars_refunded'])
            unresolved = bool(row['rub_refund_unresolved'] if currency == 'RUB' else row['stars_refund_unresolved'])
            if refunded > amount or (str(row['provider_status']).lower() == 'refunded' and refunded != amount):
                unresolved = True
            if refunded <= amount:
                bucket['confirmed_refund_minor'] += refunded
            bucket['unresolved_refund_count'] += int(unresolved)
        for currency, bucket in totals.items():
            if bucket['unverified_count'] == 0 and bucket['unresolved_refund_count'] == 0:
                bucket.update(calculate_unit_economics(currency=currency, gross_revenue=bucket['gross_captured_minor'],
                                                      refunds=bucket['confirmed_refund_minor']))
    else:
        for bucket in totals.values():
            bucket['gross_captured_minor'] = bucket['confirmed_refund_minor'] = bucket['captured_count'] = None
    return {'evidence_available': evidence, 'currency_units': {'RUB': 'kopecks', 'XTR': 'whole_stars'},
            'period_basis': 'capture_cohort_refunds_to_date', 'currencies': totals,
            'missing_inputs': ['verified_ad_spend', 'provider_fees', 'variable_costs', 'cohort_cost_and_retention'],
            'subscription_status': 'unknown_no_verified_expiring_entitlement_history'}
