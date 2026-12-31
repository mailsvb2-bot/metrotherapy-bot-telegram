"""Read-only commercial facts from the canonical payment and refund ledgers.

Never substitutes an invoice, entitlement, advertising estimate or a gift claim
for captured money. Currency units remain distinct; unmeasured inputs are null.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN

_CURRENCIES = ('RUB', 'XTR')
_LTV_DAYS = (7, 14, 30, 60, 90, 180)
_LTV_BASIS = ('Net receipts before payment fees per mature observed paying buyer; first verified fulfillment in the selected cohort, '
              'captures in [first fulfillment, first fulfillment + N days), matched refunds recorded through report time. '
              'Gift purchases belong only to the buyer. RUB and XTR calculated independently with the same buyer denominator. '
              'Not profit, forecast, or proof of pre-ledger history.')
_CAPTURED = frozenset({'succeeded', 'paid', 'success', 'captured', 'refunded'})
_EXCLUDED = frozenset({'canceled', 'cancelled', 'failed', 'waiting_for_capture', 'pending', 'created', 'expired'})
_REQUIRED = ('payments', 'gift_claims', 'practice_token_lots', 'yookassa_refunds', 'telegram_stars_refunds')


def _timestamp(value: Any) -> datetime | None:
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if result.tzinfo is None:
            result = result.replace(tzinfo=timezone.utc)
        return result.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _base_rows(conn: Any, user_id: int | None = None, *, cohort: bool = False) -> list[dict[str, Any]] | None:
    # Detect older schemas without triggering a failed PostgreSQL transaction.
    for table in _REQUIRED:
        if not conn.execute(f'PRAGMA table_info({table})').fetchall():  # nosec B608 - fixed identifiers
            return None
    cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(payments)').fetchall()}
    if not {'processing_status', 'side_effects_done_at_utc', 'granted_at_utc', 'provider_status', 'problem'} <= cols:
        return None
    # Only nonempty provider payment references can prove a package purchase.
    # State the partial-index predicate explicitly in both lot lookups so
    # SQLite/PostgreSQL need not rescan all issued lots for each receipt.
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
                    AND l.provider_payment_id<>'' AND l.user_id=f.user_id AND l.granted_tokens>0) AS own_package,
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
    if cohort:
        identity_cols = {str(r[1]) for r in conn.execute('PRAGMA table_info(account_merge_log)').fetchall()}
        identity_history = (
            "EXISTS(SELECT 1 FROM account_merge_log m WHERE m.status='applied' "
            "AND (m.source_account_id=f.user_id OR m.target_account_id=f.user_id))"
            if {"status", "source_account_id", "target_account_id"} <= identity_cols else "1"
        )
        # Expand refund evidence in the *same* statement as captures for a
        # consistent read snapshot (no second read between ledger transitions).
        # Only the report uses this heavier projection, not the payment hook.
        query = query.replace("FROM facts f ORDER BY f.id ASC", """
            ,(SELECT COUNT(*) FROM gift_claims g WHERE g.provider=f.provider
                AND g.provider_payment_id=f.purchase_id) AS gift_count
            ,(SELECT MIN(g.paid_at) FROM gift_claims g WHERE g.provider=f.provider
                AND g.provider_payment_id=f.purchase_id AND g.buyer_user_id=f.user_id) AS gift_paid_at
            ,(SELECT COUNT(*) FROM practice_token_lots l WHERE l.provider=f.provider
                AND l.provider_payment_id=f.purchase_id AND l.provider_payment_id<>'' AND l.granted_tokens>0) AS payment_lot_count
            ,EXISTS(SELECT 1 FROM practice_token_lots l WHERE l.user_id=f.user_id
                AND l.provider='legacy' AND l.granted_tokens>0) AS legacy_history
            ,COHORT_IDENTITY_AMBIGUITY AS identity_merge_ambiguous
            ,(SELECT COUNT(*) FROM payments p WHERE f.provider='yookassa'
                AND p.provider_charge_id=f.purchase_id) AS rub_payment_id_count
            ,yr.refund_id AS rub_refund_id,yr.user_id AS rub_refund_user,yr.currency AS rub_refund_currency
            ,yr.payment_amount_minor AS rub_refund_payment_amount,yr.amount_minor AS rub_refund_amount
            ,yr.status AS rub_refund_status,yr.processed_at AS rub_refund_at
            ,sr.telegram_charge_id AS stars_refund_id,sr.payment_user_id AS stars_refund_user
            ,sr.status AS stars_refund_status,sr.provider_refunded_at AS stars_refund_at
            FROM facts f
            LEFT JOIN yookassa_refunds yr ON f.provider='yookassa' AND yr.payment_id=f.purchase_id
            LEFT JOIN telegram_stars_refunds sr ON f.provider='telegram_stars' AND sr.telegram_charge_id=f.purchase_id
            ORDER BY f.id ASC
        """).replace("COHORT_IDENTITY_AMBIGUITY", identity_history)
    rows = [dict(row) for row in conn.execute(query, ("yookassa:%", int(user_id is not None), SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX, int(user_id is not None), user_id or 0)).fetchall()]
    if not cohort:
        return rows
    grouped: dict[int, dict[str, Any]] = {}
    for row in rows:
        record = grouped.setdefault(row["id"], {**row, "ltv_refunds": []})
        if row.get("rub_refund_id") is not None:
            record["ltv_refunds"].append({
                "id": row["rub_refund_id"], "user_id": row["rub_refund_user"],
                "currency": row["rub_refund_currency"], "payment_amount": row["rub_refund_payment_amount"],
                "amount": row["rub_refund_amount"], "status": row["rub_refund_status"], "at": row["rub_refund_at"],
            })
        if row.get("stars_refund_id") is not None:
            record["ltv_refunds"].append({
                "id": row["stars_refund_id"], "user_id": row["stars_refund_user"], "currency": "XTR",
                "payment_amount": row["amount"], "amount": row["amount"], "status": row["stars_refund_status"],
                "at": row["stars_refund_at"],
            })
    return list(grouped.values())


def _classified(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captured = []
    for row in rows:
        status = str(row.get('provider_status') or '').lower()
        if status in _EXCLUDED:
            continue
        row['captured'] = (status in _CAPTURED and row.get('provider') in {'yookassa','telegram_stars'}
                           and type(row.get('amount')) is int and row['amount'] > 0 and bool(row.get('purchase_id')))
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
            history.setdefault(row['user_id'] if type(row.get('user_id')) is int else 0, []).append(row)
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


def _ltv_missing(reason: str = "payment_schema_or_period_unavailable") -> dict[str, Any]:
    return {"status": "missing_evidence", "reason": reason, "mature_buyers": None,
            "immature_buyers": None, "ambiguous_buyers": None, "net_receipts_before_fees_minor": None}


def _ledger_timestamp(value: Any) -> datetime | None:
    # Provider fulfillment/refund timestamps are written as timezone-aware UTC.
    # Older bare dates are not sufficiently precise to locate a cohort/window.
    try:
        if not isinstance(value, str) or "T" not in value:
            return None
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _capture_is_verified(row: dict[str, Any], now: datetime) -> bool:
    completed = _ledger_timestamp(row.get("side_effects_done_at_utc"))
    granted = _ledger_timestamp(row.get("granted_at_utc"))
    if not completed or not granted or not granted <= completed <= now:
        return False
    if (str(row.get("provider_status") or "").lower() not in {"succeeded", "refunded"}
            or row.get("provider") not in {"yookassa", "telegram_stars"}
            or not isinstance(row.get("purchase_id"), str) or not row["purchase_id"].strip()
            or type(row.get("amount")) is not int or row["amount"] <= 0):
        return False
    if row["provider"] == "yookassa" and row.get("rub_payment_id_count") != 1:
        return False
    processing = row.get("processing_status")
    if processing == "side_effects_done":
        if row.get("problem"):
            return False
    elif processing not in {"refund_partial_recorded", "refund_action_required", "refunded"}:
        return False
    # A paid gift is a purchase by the payer, not by the later beneficiary.
    # Amount and fulfillment come from payments; claim is only kind/buyer proof.
    if row.get("gift_count"):
        paid_at_raw = row.get("gift_paid_at")
        # SQL CURRENT_TIMESTAMP is UTC; a date-only value cannot establish a paid gift fact.
        paid_at = _timestamp(paid_at_raw) if isinstance(paid_at_raw, str) and len(paid_at_raw) >= 19 else None
        return bool(row.get("gift") and row["gift_count"] == 1 and paid_at
                    and paid_at <= now and row.get("payment_lot_count") == 0)
    return bool(row.get("own_package") and row.get("payment_lot_count") == 1)


def _net_capture(row: dict[str, Any], now: datetime) -> int | None:
    """Restate a captured receipt by all exact matched, confirmed refunds known now."""
    completed = _ledger_timestamp(row.get("side_effects_done_at_utc"))
    amount = row["amount"]
    refunded = 0
    identities = set()
    for refund in row.get("ltv_refunds", []):
        at = _ledger_timestamp(refund.get("at"))
        statuses = {"completed", "partial_recorded"} if row["provider"] == "yookassa" else {"provider_refunded", "completed"}
        if (not completed or at is None or not completed <= at <= now or refund.get("status") not in statuses
                or refund.get("user_id") != row["user_id"] or refund.get("currency") != row["currency"].upper()
                or type(refund.get("payment_amount")) is not int or refund["payment_amount"] != amount
                or type(refund.get("amount")) is not int or refund["amount"] <= 0
                or not refund.get("id") or refund["id"] in identities):
            return None
        identities.add(refund["id"])
        refunded += refund["amount"]
    # Reconcile the detailed same-snapshot facts with the preexisting ledger
    # totals and refusal states; a missing/foreign/over-refund cannot be zero.
    expected = row["rub_refunded"] if row["provider"] == "yookassa" else amount * int(row["stars_refunded"])
    unresolved = row["rub_refund_unresolved"] if row["provider"] == "yookassa" else row["stars_refund_unresolved"]
    if (unresolved or refunded != expected or refunded > amount
            or (row.get("provider_status") == "refunded" and refunded != amount)
            or (row.get("processing_status") == "refund_action_required")):
        return None
    return amount - refunded


def read_sales_payment_evidence_in_conn(
    conn: Any, *, now: datetime, user_id: int | None = None,
) -> dict[int, dict[str, Any]] | None:
    """Current verified fulfilled receipts by payer for the operational Sales Desk.

    No advertising attribution required. Return None if the payment schema is
    unavailable. A missing buyer in a readable ledger has no observed receipts;
    an uncertain receipt or refund is not a zero amount in its currency.
    """
    if now.utcoffset() != timedelta(0):
        raise ValueError("sales payment evidence requires UTC")
    facts = _base_rows(conn, user_id, cohort=True)
    if facts is None:
        return None
    buyers: dict[int, dict[str, Any]] = {}
    for row in facts:
        uid = row["user_id"]
        if type(uid) is not int or uid <= 0 or SYNTHETIC_USER_ID_MIN <= uid <= SYNTHETIC_USER_ID_MAX:
            continue
        status = str(row.get("provider_status") or "").lower()
        if status in _EXCLUDED and not any((row.get("granted_at_utc"), row.get("side_effects_done_at_utc"),
                                             row.get("gift_count"), row.get("payment_lot_count"), row.get("ltv_refunds"))):
            continue
        buyer = buyers.setdefault(uid, {
            "verified_purchases": 0, "paid_at": None,
            "net_by_currency": dict.fromkeys(_CURRENCIES, 0),
        })
        currency = str(row.get("currency") or "").upper()
        nets = buyer["net_by_currency"]
        if currency not in nets:
            for known_currency in nets:
                nets[known_currency] = None
            continue
        if not _capture_is_verified(row, now):
            nets[currency] = None
            continue
        buyer["verified_purchases"] += 1
        completed = _ledger_timestamp(row["side_effects_done_at_utc"])
        # _capture_is_verified already established this timestamp.
        if completed is not None:
            buyer["paid_at"] = max(buyer["paid_at"] or completed.isoformat(), completed.isoformat())
        net = _net_capture(row, now)
        if net is None:
            nets[currency] = None
        elif nets[currency] is not None:
            nets[currency] += net
    return buyers


@dataclass(frozen=True)
class VerifiedReceiptMoney:
    """Local canonical fulfillment; never includes payer, invoice or charge identity."""
    currency: str
    gross_minor: int
    net_minor: int | None
    completed_at: datetime


def empty_receipt_money() -> dict[str, dict[str, Any]]:
    return {currency: {"payments": 0, "gross_minor": None, "net_minor": None, "net_complete": True}
            for currency in _CURRENCIES}


def add_receipt_money(bucket: dict[str, dict[str, Any]], facts: list[VerifiedReceiptMoney], *, through: datetime) -> None:
    """Aggregate already verified, nonduplicate objects within the receipt horizon."""
    for fact in facts:
        if fact.completed_at > through:
            continue
        item = bucket[fact.currency]
        item["payments"] += 1
        item["gross_minor"] = (item["gross_minor"] or 0) + fact.gross_minor
        if fact.net_minor is None:
            item["net_complete"] = False
            item["net_minor"] = None
        elif item["net_complete"]:
            item["net_minor"] = (item["net_minor"] or 0) + fact.net_minor


def read_fulfilled_counts_in_conn(conn: Any, *, start: str | None = None,
                                  now: datetime | None = None) -> dict[str, Any]:
    """Verified gross fulfilled purchases, independently of advertising previews.

    Reuse the canonical capture/refund proof. Count each purchase once; a
    refunded fulfilled purchase remains historical, with refunds separately
    reported. Ambiguous facts are not silently converted to zero.
    """
    as_of = now or datetime.now(timezone.utc)
    period_start = _timestamp(start) if start else None
    rows = _base_rows(conn, cohort=True)
    evidence = rows is not None and (not start or period_start is not None)
    fields = ("products", "gifts", "with_confirmed_refund", "fully_refunded", "refund_review")
    providers: dict[str, dict[str, Any]] = {
        provider: {"currency": currency, **dict.fromkeys(fields, 0 if evidence else None)}
        for provider, currency in (("yookassa", "RUB"), ("telegram_stars", "XTR"))
    }
    unverified = 0
    if evidence:
        for row in rows or []:
            completed = _ledger_timestamp(row.get("side_effects_done_at_utc"))
            if period_start is not None and completed is not None and completed < period_start:
                continue
            if (str(row.get("provider_status") or "").lower() in _EXCLUDED
                    and any((row.get("granted_at_utc"), row.get("side_effects_done_at_utc"),
                             row.get("gift_count"), row.get("payment_lot_count"), row.get("ltv_refunds")))):
                unverified += 1
        for row in _classified(rows or []):
            completed = _ledger_timestamp(row.get("side_effects_done_at_utc"))
            if period_start is not None and completed is not None and completed < period_start:
                continue
            if not _capture_is_verified(row, as_of):
                if row["captured"] or row.get("granted_at_utc") or row.get("side_effects_done_at_utc"):
                    unverified += 1
                continue
            bucket = providers[row["provider"]]
            bucket["gifts" if row["gift"] else "products"] += 1
            net = _net_capture(row, as_of)
            if net is None:
                bucket["refund_review"] += 1
            else:
                bucket["with_confirmed_refund"] += int(net < row["amount"])
                bucket["fully_refunded"] += int(net == 0)
    return {"evidence_available": evidence, "period_basis": "canonical_fulfillment_utc",
            "providers": providers, "unverified_count": unverified if evidence else None}


def _cohort_ltv(rows: list[dict[str, Any]], *, start: datetime | None,
                now: datetime, totals: dict[str, Any]) -> None:
    # Cohort is anchored on the first *payer* purchase, across both currencies.
    # No ambiguous legacy row, unverified receipt, or grafted beneficiary can
    # become a new customer by being ignored. Only confirmed pre-cohort
    # fulfillment proves someone is not a new payer within the chosen period.
    buyers: dict[int, list[tuple[dict[str, Any], datetime | None, bool]]] = {}
    for row in rows:
        status = str(row.get("provider_status") or "").lower()
        if status in _EXCLUDED and not any((row.get("granted_at_utc"), row.get("side_effects_done_at_utc"),
                                             row.get("gift_count"), row.get("payment_lot_count"), row.get("ltv_refunds"))):
            continue
        buyer = row["user_id"] if type(row.get("user_id")) is int else 0
        buyers.setdefault(buyer, []).append((row, _ledger_timestamp(row.get("side_effects_done_at_utc")),
                                             _capture_is_verified(row, now)))
    uncertain_cohort = 0
    anchored = []
    for buyer, history in buyers.items():
        known_dates = [at for _, at, verified in history if verified and at is not None]
        first = min(known_dates) if known_dates else None
        if start is not None and first is not None and first < start:
            continue
        if (first is None or buyer <= 0 or SYNTHETIC_USER_ID_MIN <= buyer <= SYNTHETIC_USER_ID_MAX
                or any(row.get("legacy_history") or row.get("identity_merge_ambiguous")
                       or (not verified and (at is None or at <= first))
                       for row, at, verified in history)):
            uncertain_cohort += 1
            continue
        # First adjacent duplicate charge is prevented by the canonical UNIQUE
        # telegram_charge_id and provider ID count. Distinct verified purchases
        # at the same timestamp are all counted; order within that instant is
        # immaterial for a buyer-anchored horizon.
        anchored.append((first, history))

    for days in _LTV_DAYS:
        mature = [(first, history) for first, history in anchored if now - first >= timedelta(days=days)]
        immature = len(anchored) - len(mature)
        net = dict.fromkeys(_CURRENCIES, 0)
        ambiguous = dict.fromkeys(_CURRENCIES, uncertain_cohort)
        for first, history in mature:
            # One horizon is half-open: a repeat exactly at N days is not a
            # receipt of the preceding N days. Refunds later than the horizon
            # still reduce that capture, explicitly labelled restatement.
            cutoff = first + timedelta(days=days)
            blocked: set[str] = set()
            for row, at, verified in history:
                if at is not None and at >= cutoff and at <= now:
                    continue
                currency = str(row.get("currency") or "").upper()
                if not verified or at is None or at < first or currency not in net:
                    blocked.update((currency,) if currency in net else _CURRENCIES)
                    continue
                amount = _net_capture(row, now)
                if amount is None:
                    blocked.add(currency)
                else:
                    net[currency] += amount
            for currency in blocked:
                ambiguous[currency] += 1
        for currency in _CURRENCIES:
            if ambiguous[currency]:
                status, reason = "missing_evidence", ("cohort_purchase_history_unverified" if uncertain_cohort
                                                       else "capture_or_refund_evidence_incomplete")
            elif not mature:
                status, reason = (("not_mature", "cohort_not_mature") if immature
                                  else ("no_eligible_buyers", "no_observed_paying_buyers"))
            else:
                status, reason = "verified", "verified_observed_buyer_cohort"
                totals[currency]["ltv_minor"][str(days)] = str((Decimal(net[currency]) / Decimal(len(mature))).quantize(Decimal("0.0001")))
            totals[currency]["ltv_evidence"][str(days)] = {
                "status": status, "reason": reason, "mature_buyers": len(mature),
                "immature_buyers": immature, "ambiguous_buyers": ambiguous[currency],
                "net_receipts_before_fees_minor": net[currency] if status == "verified" else None,
            }


def _blank() -> dict[str, Any]:
    return {
        'gross_captured_minor': 0, 'confirmed_refund_minor': 0, 'net_receipts_before_fees_minor': None,
        'captured_count': 0, 'unverified_count': 0, 'unresolved_refund_count': 0,
        'purchase_kinds': {'first_purchase': 0, 'repeat_package_purchase': 0, 'gift_paid': 0,
                           'purchase_kind_unknown': 0},
        'subscription_renewals': None, 'subscription_reactivations': None,
        'ad_spend_minor': None, 'provider_fees_minor': None, 'cost_minor': None,
        'profit_minor': None, 'contribution_after_ads_minor': None, 'cac_minor': None, 'cpa_minor': None, 'romi': None, 'roas': None,
        'ltv_minor': {str(days): None for days in _LTV_DAYS},
        'ltv_evidence': {str(days): _ltv_missing() for days in _LTV_DAYS},
    }


def read_commercial_economics_in_conn(conn: Any, *, start: str | None = None, user_id: int | None = None) -> dict[str, Any]:
    synthetic_user = user_id is not None and SYNTHETIC_USER_ID_MIN <= user_id <= SYNTHETIC_USER_ID_MAX
    rows = None if synthetic_user else _base_rows(conn, user_id, cohort=True)
    now = datetime.now(timezone.utc)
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
        _cohort_ltv(rows or [], start=period_start, now=now, totals=totals)
        for currency, bucket in totals.items():
            if bucket['unverified_count'] == 0 and bucket['unresolved_refund_count'] == 0:
                bucket.update(calculate_unit_economics(currency=currency, gross_revenue=bucket['gross_captured_minor'],
                                                      refunds=bucket['confirmed_refund_minor']))
    else:
        for bucket in totals.values():
            bucket['gross_captured_minor'] = bucket['confirmed_refund_minor'] = bucket['captured_count'] = None
            if synthetic_user:
                bucket['ltv_evidence'] = {str(days): _ltv_missing("synthetic_user_excluded") for days in _LTV_DAYS}
    return {'evidence_available': evidence, 'currency_units': {'RUB': 'kopecks', 'XTR': 'whole_stars'},
            'period_basis': 'capture_cohort_refunds_to_date', 'currencies': totals,
            'ltv_basis': _LTV_BASIS, 'ltv_as_of_utc': now.isoformat(),
            'missing_inputs': ['verified_ad_spend', 'provider_fees', 'variable_costs', 'cohort_cost_and_retention'],
            'subscription_status': 'unknown_no_verified_expiring_entitlement_history'}
