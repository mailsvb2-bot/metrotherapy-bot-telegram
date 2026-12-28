from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any

from services.db import db, tx
from services.migrations._helpers import table_exists
from services.gift_claims import is_gift_token, mark_gift_paid, normalize_gift_token
from services.messenger.platforms import normalize_platform
from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN
from services.payments.yookassa_quotes import checkout_payment_problem
from services.practice_token_contract import ALL_PRACTICE_PACKAGES
from services.practice_tokens import grant_tokens_for_payment
from services.premium_entitlements import grant_premium_entitlements_for_payment

log = logging.getLogger(__name__)

_GRANT_KINDS = {"tokens", "practices", "practice_package"}
_WAITING_PROVIDER_STATUSES = {"pending", "waiting_for_capture"}
_TERMINAL_BAD_PROVIDER_STATUSES = {"canceled", "cancelled", "failed", "refunded"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _amount_to_minor_units(amount: dict[str, Any] | None) -> int:
    if not amount:
        return 0
    raw = str(amount.get("value") or "0").replace(",", ".").strip()
    try:
        value = Decimal(raw).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return 0
    return int(value * 100)


def _metadata_user_id(metadata: dict[str, Any] | None) -> int:
    if not metadata:
        return 0
    for key in ("external_user_id", "user_id", "telegram_user_id"):
        value = str(metadata.get(key) or "").strip()
        if not value:
            continue
        try:
            parsed = int(value, 10)
        except ValueError:
            continue
        if str(parsed) == value and parsed != 0:
            return parsed
    return 0


def _metadata_platform(metadata: dict[str, Any] | None) -> str:
    if not metadata:
        return "telegram"
    return normalize_platform(str(metadata.get("source") or metadata.get("platform") or "telegram"))


@dataclass(frozen=True)
class ReconciliationResult:
    ok: bool
    provider: str
    provider_payment_id: str
    status: str
    event: str
    inserted: bool
    problem: str = ""
    processing_status: str = ""
    side_effects_done: bool = False


@dataclass(frozen=True)
class PaymentLedgerState:
    provider_status: str
    processing_status: str
    problem: str
    processing_error: str


@dataclass(frozen=True)
class PaymentFactWriteResult:
    inserted: bool
    preserved_refund: PaymentLedgerState | None = None
    scope_conflict: bool = False


def _problem_join(*items: str) -> str:
    return ";".join(item for item in items if item)


def _row_value(row: Any, key: str, index: int) -> Any:
    if hasattr(row, "keys"):
        return row[key]
    return row[index]


def _refund_state(provider_status: str, processing_status: str) -> bool:
    provider = str(provider_status or "").strip().lower()
    processing = str(processing_status or "").strip().lower()
    return provider == "refunded" or processing == "refunded" or processing.startswith("refund_")


def _preserved_refund_result(
    *,
    payment_id: str,
    event: str,
    incoming_status: str,
    state: PaymentLedgerState,
) -> ReconciliationResult:
    log.info(
        "YooKassa payment event preserved refund state: payment_id=%s incoming_status=%s local_status=%s processing_status=%s",
        payment_id,
        incoming_status,
        state.provider_status,
        state.processing_status,
    )
    return ReconciliationResult(
        ok=True,
        provider="yookassa",
        provider_payment_id=payment_id,
        status=state.provider_status or incoming_status,
        event=event,
        inserted=False,
        problem=state.problem,
        processing_status=state.processing_status,
        side_effects_done=state.processing_status == "refunded",
    )


def _is_succeeded_payment(*, event: str, status: str) -> bool:
    return event == "payment.succeeded" or status == "succeeded"


def _is_grant_candidate(*, event: str, status: str, metadata: dict[str, Any]) -> bool:
    if not _is_succeeded_payment(event=event, status=status):
        return False
    kind = str(metadata.get("kind") or "").strip().lower()
    package_id = str(metadata.get("package_id") or "").strip()
    return kind in _GRANT_KINDS or bool(package_id)


def _initial_processing_status(*, event: str, status: str, metadata: dict[str, Any]) -> str:
    if _is_grant_candidate(event=event, status=status, metadata=metadata):
        return "grant_pending"
    normalized_status = str(status or "").strip().lower()
    if normalized_status in _WAITING_PROVIDER_STATUSES:
        return "provider_waiting"
    if normalized_status in _TERMINAL_BAD_PROVIDER_STATUSES:
        return "provider_terminal_problem"
    if _is_succeeded_payment(event=event, status=status):
        return "provider_succeeded"
    return "received"


def _final_processing_status(
    *,
    event: str,
    status: str,
    metadata: dict[str, Any],
    problem: str,
) -> str:
    if problem:
        return "action_required"
    if _is_grant_candidate(event=event, status=status, metadata=metadata):
        return "side_effects_done"
    normalized_status = str(status or "").strip().lower()
    if normalized_status in _WAITING_PROVIDER_STATUSES:
        return "provider_waiting"
    if normalized_status in _TERMINAL_BAD_PROVIDER_STATUSES:
        return "provider_terminal_problem"
    if _is_succeeded_payment(event=event, status=status):
        return "provider_succeeded"
    return "received"


def _practice_package_payment_problem(*, package_id: str, amount_minor: int, currency: str) -> str:
    # Unquoted invoices predate editable prices; do not compare them with
    # today's catalog once it becomes configurable.
    package = next((item for item in ALL_PRACTICE_PACKAGES if item.package_id == package_id.strip()), None)
    if package is None:
        return "unknown_package_id_for_practice_grant"
    if str(currency or "").strip().upper() != "RUB":
        return "currency_mismatch_for_practice_grant"
    expected_minor = int(package.price_rub) * 100
    if int(amount_minor) != expected_minor:
        return "amount_mismatch_for_practice_grant"
    return ""


def _mark_paid_gift_if_needed(
    *,
    event: str,
    status: str,
    payment_id: str,
    user_id: int,
    metadata: dict[str, Any],
    package_id: str,
) -> str:
    succeeded = _is_succeeded_payment(event=event, status=status)
    if not succeeded:
        return ""
    gift_token = normalize_gift_token(str(metadata.get("gift_token") or ""))
    if not gift_token:
        return ""
    if not is_gift_token(gift_token):
        return "invalid_gift_token"
    if not package_id:
        return "missing_package_id_for_gift_claim"
    try:
        mark_gift_paid(
            gift_token=gift_token,
            buyer_user_id=int(user_id or 0),
            package_id=package_id,
            provider="yookassa",
            provider_payment_id=payment_id,
            source_platform=_metadata_platform(metadata),
            payment_guard=lambda conn: _require_yookassa_grant(conn, payment_id=payment_id, user_id=int(user_id)),
        )
    except (RuntimeError, ValueError) as exc:
        log.exception("Gift paid mark failed for YooKassa payment_id=%s", payment_id)
        return f"gift_mark_failed:{type(exc).__name__}"
    return ""


def _grant_practices_if_needed(
    *,
    event: str,
    status: str,
    payment_id: str,
    user_id: int,
    metadata: dict[str, Any],
    amount_minor: int,
    currency: str,
    checkout_quoted: bool = False,
) -> str:
    kind = str(metadata.get("kind") or "").strip().lower()
    package_id = str(metadata.get("package_id") or "").strip()
    succeeded = _is_succeeded_payment(event=event, status=status)
    if not succeeded:
        return ""
    if kind not in _GRANT_KINDS and not package_id:
        return ""
    if not user_id:
        return "missing_user_id_for_practice_grant"
    if not package_id:
        return "missing_package_id_for_practice_grant"
    payment_problem = "" if checkout_quoted else _practice_package_payment_problem(
        package_id=package_id,
        amount_minor=amount_minor,
        currency=currency,
    )
    if payment_problem:
        return payment_problem
    gift_problem = _mark_paid_gift_if_needed(
        event=event,
        status=status,
        payment_id=payment_id,
        user_id=user_id,
        metadata=metadata,
        package_id=package_id,
    )
    if gift_problem:
        return gift_problem
    if normalize_gift_token(str(metadata.get("gift_token") or "")):
        log.info("Gift package paid; direct buyer grant skipped: payment_id=%s user_id=%s package_id=%s", payment_id, user_id, package_id)
        return ""
    try:
        inserted, wallet, _ledger_id = grant_tokens_for_payment(
            provider="yookassa",
            provider_payment_id=payment_id,
            user_id=int(user_id),
            package_id=package_id,
            source="yookassa_webhook",
            payment_guard=lambda conn: _require_yookassa_grant(conn, payment_id=payment_id, user_id=int(user_id)),
        )
        premium = grant_premium_entitlements_for_payment(
            provider="yookassa",
            provider_payment_id=payment_id,
            user_id=int(user_id),
            package_id=package_id,
            source="yookassa_webhook",
            fallback_platform=_metadata_platform(metadata),
            payment_guard=lambda conn: _require_yookassa_grant(conn, payment_id=payment_id, user_id=int(user_id)),
        )
    except (RuntimeError, ValueError) as exc:
        log.exception("Practice token or premium grant failed for YooKassa payment_id=%s", payment_id)
        return f"practice_grant_failed:{type(exc).__name__}"
    log.info(
        "Practice package processed: payment_id=%s user_id=%s package_id=%s inserted=%s balance=%s premium_outbox=%s consultation=%s",
        payment_id,
        user_id,
        package_id,
        inserted,
        wallet.available_tokens,
        premium.outbox_created,
        premium.consultation_request_created,
    )
    return ""



class YooKassaPaymentScopeConflict(RuntimeError):
    pass


def read_yookassa_payment_row_in_conn(conn: Any, payment_id: str, *, lock: bool = False) -> Any:
    """Existing provider fact only; never reinterpret an XTR/unbound charge.

    Legacy non-XTR provider payments remain readable. A provider charge can
    coincide with a different provider's identifier; only the exact scoped
    YooKassa row is eligible and an ambiguous scope fails closed.
    """
    query = (
        "SELECT * FROM payments WHERE (provider_charge_id=? OR telegram_charge_id=?) "
        "AND user_id IS NOT NULL AND telegram_payer_external_id IS NULL "
        "AND UPPER(TRIM(COALESCE(currency,'')))<>'XTR' "
        "AND SUBSTR(LOWER(TRIM(COALESCE(payload,''))),1,4)<>'xtr:'"
    )
    params = (payment_id, f"yookassa:{payment_id}")
    rows = conn.execute(query, params).fetchall()
    if len(rows) > 1:
        raise YooKassaPaymentScopeConflict("yookassa_payment_scope_conflict")
    if not rows:
        return None
    row = rows[0]
    if not lock:
        return row
    conn.execute("UPDATE payments SET processing_status=processing_status WHERE id=?", (row["id"],))
    current = conn.execute(query, params).fetchall()
    if len(current) != 1 or current[0]["id"] != row["id"]:
        raise YooKassaPaymentScopeConflict("yookassa_payment_scope_conflict")
    return current[0]



def _require_yookassa_grant(conn: Any, *, payment_id: str, user_id: int) -> None:
    row = read_yookassa_payment_row_in_conn(conn, payment_id, lock=True)
    if (row is None or row["user_id"] != user_id or row["provider_status"] != "succeeded"
            or _refund_state(row["provider_status"], row["processing_status"])):
        raise YooKassaPaymentScopeConflict("yookassa_payment_fulfillment_unavailable")


def _record_payment_fact(
    *,
    payment_id: str,
    synthetic_charge_id: str,
    user_id: int,
    kind: str,
    amount_minor: int,
    currency: str,
    status: str,
    provider_event_id: str,
    raw: str,
    reconciled_at: str,
    problem: str,
    processing_status: str,
    granted_at_utc: str | None = None,
    side_effects_done_at_utc: str | None = None,
    processing_error: str = "",
) -> PaymentFactWriteResult:
    """Insert/update the provider payment ledger before side-effect grants.

    Refund processing is monotonic. Once the local ledger enters a completed,
    partial or action-required refund state, a delayed payment event may refresh
    provider evidence but cannot overwrite refund status, problems or processing
    state. The returned preserved state lets the caller stop before any grant.
    """

    with db() as conn:
        with tx(conn):
            try:
                row = read_yookassa_payment_row_in_conn(conn, payment_id, lock=True)
            except YooKassaPaymentScopeConflict:
                return PaymentFactWriteResult(inserted=False, scope_conflict=True)
            if row:
                if row["user_id"] != user_id or int(row["amount"] or 0) != amount_minor or (row["currency"] or "RUB") != currency:
                    return PaymentFactWriteResult(inserted=False, scope_conflict=True)
                existing = PaymentLedgerState(
                    provider_status=str(_row_value(row, "provider_status", 1) or ""),
                    processing_status=str(_row_value(row, "processing_status", 2) or ""),
                    problem=str(_row_value(row, "problem", 3) or ""),
                    processing_error=str(_row_value(row, "processing_error", 4) or ""),
                )
                if _refund_state(existing.provider_status, existing.processing_status):
                    conn.execute(
                        """
                        UPDATE payments
                        SET provider_event_id=?, provider_raw=?, reconciled_at=?
                        WHERE id=?
                        """.strip(),
                        (
                            provider_event_id,
                            raw,
                            reconciled_at,
                            row["id"],
                        ),
                    )
                    return PaymentFactWriteResult(inserted=False, preserved_refund=existing)

                conn.execute(
                    """
                    UPDATE payments
                    SET provider_status=?, provider_event_id=?, provider_raw=?, reconciled_at=?, problem=?,
                        processing_status=?,
                        granted_at_utc=COALESCE(granted_at_utc, ?),
                        side_effects_done_at_utc=COALESCE(side_effects_done_at_utc, ?),
                        processing_error=?
                    WHERE id=?
                    """.strip(),
                    (
                        status,
                        provider_event_id,
                        raw,
                        reconciled_at,
                        problem,
                        processing_status,
                        granted_at_utc,
                        side_effects_done_at_utc,
                        processing_error,
                        row["id"],
                    ),
                )
                return PaymentFactWriteResult(inserted=False)

            if currency == "XTR" or conn.execute(
                "SELECT 1 FROM payments WHERE telegram_charge_id=?", (synthetic_charge_id,),
            ).fetchone():
                return PaymentFactWriteResult(inserted=False, scope_conflict=True)
            conn.execute(
                """
                INSERT INTO payments(
                    user_id, telegram_charge_id, provider_charge_id, payload,
                    amount, currency, created_at,
                    provider_status, provider_event_id, provider_raw, reconciled_at, problem,
                    processing_status, granted_at_utc, side_effects_done_at_utc, processing_error
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """.strip(),
                (
                    int(user_id),
                    synthetic_charge_id,
                    payment_id,
                    f"yookassa:{kind}",
                    int(amount_minor),
                    currency,
                    reconciled_at,
                    status,
                    provider_event_id,
                    raw,
                    reconciled_at,
                    problem,
                    processing_status,
                    granted_at_utc,
                    side_effects_done_at_utc,
                    processing_error,
                ),
            )
            return PaymentFactWriteResult(inserted=True)


def _reconcile_refunds_waiting_for_payment(payment_id: str) -> PaymentLedgerState | None:
    """Replay verified refund facts that arrived before their payment fact.

    The refund webhook is persisted before the payment exists. Once the payment
    fact arrives, replay those stored provider facts through the canonical refund
    processor before any entitlement grant can happen.
    """
    with db() as conn:
        if not table_exists(conn, "yookassa_refunds"):
            # Compatibility with focused unit/legacy schemas that intentionally
            # omit the refund ledger. Production migrations create this table.
            return None
        rows = conn.execute(
            """
            SELECT provider_raw
            FROM yookassa_refunds
            WHERE payment_id=? AND problem='payment_not_found'
            ORDER BY created_at ASC, refund_id ASC
            """.strip(),
            (payment_id,),
        ).fetchall()
    if not rows:
        return None

    from services.payments.yookassa_refunds import record_yookassa_refund

    for row in rows:
        raw = _row_value(row, "provider_raw", 0)
        try:
            payload = json.loads(str(raw or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            log.exception("Stored YooKassa refund payload is invalid: payment_id=%s", payment_id)
            continue
        if isinstance(payload, dict):
            record_yookassa_refund(payload)

    with db() as conn:
        try:
            row = read_yookassa_payment_row_in_conn(conn, payment_id)
        except YooKassaPaymentScopeConflict:
            return PaymentLedgerState("succeeded", "refund_action_required", "payment_scope_conflict", "payment_scope_conflict")
    if not row:
        return None
    state = PaymentLedgerState(
        provider_status=str(_row_value(row, "provider_status", 0) or ""),
        processing_status=str(_row_value(row, "processing_status", 1) or ""),
        problem=str(_row_value(row, "problem", 2) or ""),
        processing_error=str(_row_value(row, "processing_error", 3) or ""),
    )
    return state if _refund_state(state.provider_status, state.processing_status) else None


def record_yookassa_webhook(payload: dict[str, Any]) -> ReconciliationResult:
    """Record a YooKassa webhook as an idempotent provider-ledger fact.

    For practice package payments, payment.succeeded grants purchased practices
    through the single practice token ledger. Gift package payments are marked as
    paid and are granted to the recipient only when the gift token is claimed.
    Duplicate YooKassa webhooks are deduped by provider_payment_id.
    """
    event = str(payload.get("event") or "").strip()
    obj = payload.get("object") or {}
    if not isinstance(obj, dict):
        obj = {}

    payment_id = str(obj.get("id") or payload.get("id") or "").strip()
    status = str(obj.get("status") or "unknown").strip() or "unknown"
    metadata = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
    amount_obj = obj.get("amount") if isinstance(obj.get("amount"), dict) else None
    amount_minor = _amount_to_minor_units(amount_obj)
    currency = str((amount_obj or {}).get("currency") or "RUB").strip().upper()
    user_id = _metadata_user_id(metadata)
    kind = str((metadata or {}).get("kind") or "payment").strip() or "payment"

    if not payment_id:
        return ReconciliationResult(
            ok=False,
            provider="yookassa",
            provider_payment_id="",
            status=status,
            event=event,
            inserted=False,
            problem="missing_provider_payment_id",
            processing_status="action_required",
            side_effects_done=False,
        )

    quote_problem = checkout_payment_problem(payment_id=payment_id, metadata=metadata, amount=amount_obj or {})
    if quote_problem:
        log.warning("YooKassa invoice did not match checkout: payment_id=%s problem=%s", payment_id, quote_problem)
        return ReconciliationResult(
            ok=False, provider="yookassa", provider_payment_id=payment_id, status=status,
            event=event, inserted=False, problem=quote_problem, processing_status="action_required",
        )

    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)[:12000]
    provider_event_id = f"yookassa:{payment_id}:{event or status}"
    synthetic_charge_id = f"yookassa:{payment_id}"
    created_at = _utc_now_iso()
    preliminary_problem = "" if user_id else "missing_user_id"
    processing_status = _initial_processing_status(event=event, status=status, metadata=metadata)

    fact_write = _record_payment_fact(
        payment_id=payment_id,
        synthetic_charge_id=synthetic_charge_id,
        user_id=int(user_id),
        kind=kind,
        amount_minor=amount_minor,
        currency=currency,
        status=status,
        provider_event_id=provider_event_id,
        raw=raw,
        reconciled_at=created_at,
        problem=preliminary_problem,
        processing_status=processing_status,
        processing_error=preliminary_problem,
    )
    if fact_write.scope_conflict:
        return ReconciliationResult(
            ok=False, provider="yookassa", provider_payment_id=payment_id, status=status,
            event=event, inserted=False, problem="payment_scope_conflict", processing_status="action_required",
        )
    if fact_write.preserved_refund is not None:
        return _preserved_refund_result(
            payment_id=payment_id,
            event=event,
            incoming_status=status,
            state=fact_write.preserved_refund,
        )
    inserted = fact_write.inserted

    early_refund_state = _reconcile_refunds_waiting_for_payment(payment_id)
    if early_refund_state is not None:
        return _preserved_refund_result(
            payment_id=payment_id,
            event=event,
            incoming_status=status,
            state=early_refund_state,
        )

    grant_problem = _grant_practices_if_needed(
        event=event,
        status=status,
        payment_id=payment_id,
        user_id=int(user_id),
        metadata=metadata,
        amount_minor=amount_minor,
        currency=currency,
        checkout_quoted=quote_problem == "",
    )
    problem = _problem_join(preliminary_problem, grant_problem)
    final_processing_status = _final_processing_status(
        event=event,
        status=status,
        metadata=metadata,
        problem=problem,
    )
    side_effects_done = final_processing_status in {"side_effects_done", "provider_succeeded"}
    grant_candidate = _is_grant_candidate(event=event, status=status, metadata=metadata)
    granted_at = created_at if grant_candidate and not problem else None
    side_effects_done_at = created_at if side_effects_done else None

    if (
        problem != preliminary_problem
        or final_processing_status != processing_status
        or side_effects_done_at is not None
        or granted_at is not None
    ):
        final_fact = _record_payment_fact(
            payment_id=payment_id,
            synthetic_charge_id=synthetic_charge_id,
            user_id=int(user_id),
            kind=kind,
            amount_minor=amount_minor,
            currency=currency,
            status=status,
            provider_event_id=provider_event_id,
            raw=raw,
            reconciled_at=created_at,
            problem=problem,
            processing_status=final_processing_status,
            granted_at_utc=granted_at,
            side_effects_done_at_utc=side_effects_done_at,
            processing_error=problem,
        )
        if final_fact.preserved_refund is not None:
            return _preserved_refund_result(payment_id=payment_id,event=event,incoming_status=status,state=final_fact.preserved_refund)
        if final_fact.scope_conflict:
            return ReconciliationResult(
                ok=False, provider="yookassa", provider_payment_id=payment_id, status=status,
                event=event, inserted=inserted, problem="payment_scope_conflict", processing_status="action_required",
            )

    log.info(
        "YooKassa webhook reconciled: payment_id=%s status=%s event=%s user_id=%s processing_status=%s problem=%s",
        payment_id,
        status,
        event,
        user_id,
        final_processing_status,
        problem or "none",
    )
    return ReconciliationResult(
        ok=True,
        provider="yookassa",
        provider_payment_id=payment_id,
        status=status,
        event=event,
        inserted=inserted,
        problem=problem,
        processing_status=final_processing_status,
        side_effects_done=side_effects_done,
    )


def _row_to_payment_problem(row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return dict(row)
    return {
        "id": row[0],
        "user_id": row[1],
        "provider_charge_id": row[2],
        "payload": row[3],
        "amount": row[4],
        "currency": row[5],
        "provider_status": row[6],
        "problem": row[7],
        "reconciled_at": row[8],
        "created_at": row[9],
        "processing_status": row[10],
        "processing_error": row[11],
        "granted_at_utc": row[12],
        "side_effects_done_at_utc": row[13],
    }


def payment_problem_summary(
    limit: int = 20,
    *,
    user_id: int | None = None,
    account_scope: str = "all",
) -> list[dict[str, Any]]:
    """Return recent payment problems, optionally separating synthetic probe IDs.

    The default deliberately preserves legacy admin/API callers. Filtering
    happens in SQL *before* LIMIT so a page of synthetic cases cannot mask
    real customer payments. Probe namespace is the canonical reserved range.
    """
    if account_scope not in {"all", "real", "synthetic"}:
        raise ValueError("account_scope must be all, real, or synthetic")
    base_query = """
        SELECT id, user_id, provider_charge_id, payload, amount, currency,
               provider_status, problem, reconciled_at, created_at,
               processing_status, processing_error, granted_at_utc, side_effects_done_at_utc
        FROM payments
        WHERE user_id IS NOT NULL AND (COALESCE(problem, '') <> ''
           OR provider_status IN ('canceled', 'cancelled', 'failed', 'refunded', 'waiting_for_capture')
           OR COALESCE(processing_status, '') IN ('grant_pending', 'action_required', 'provider_waiting', 'provider_terminal_problem'))
    """.strip()
    params: list[Any] = []
    if account_scope == "real":
        base_query += " AND user_id NOT BETWEEN ? AND ?"
        params.extend((SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX))
    elif account_scope == "synthetic":
        base_query += " AND user_id BETWEEN ? AND ?"
        params.extend((SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX))
    if user_id is not None:
        base_query += " AND user_id=?"
        params.append(int(user_id))
    base_query += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))

    with db() as conn:
        rows = conn.execute(base_query, tuple(params)).fetchall()
    return [_row_to_payment_problem(row) for row in rows]


_UNBOUND_UNRESOLVED = """
    user_id IS NULL
      AND NOT (COALESCE(provider_status, '')='refunded'
               AND COALESCE(processing_status, '')='refunded')
""".strip()


def unbound_payment_problem_count() -> int:
    """Count the separate recovery queue without exposing charge identities."""
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM payments WHERE " + _UNBOUND_UNRESOLVED,  # nosec B608 - static operator recovery filter, no external input
        ).fetchone()
    return int(row["n"] if hasattr(row, "keys") else row[0])


def unbound_payment_problem_summary(limit: int = 20) -> list[dict[str, Any]]:
    """Operator-only recovery queue for captured receipts with no admitted owner.

    Never project a missing owner as user 0 or a messenger ID. Do not select
    payload, profile data or raw provider response. Charge identity is required
    only for existing payment support/reconciliation, not customer analytics.
    The nullable schema and writer are intentionally a later release.
    """
    with db() as conn:
        rows = conn.execute(
            """
            SELECT id, telegram_charge_id, provider_charge_id, amount, currency,
                   provider_status, processing_status, created_at
            FROM payments WHERE
            """.strip() + " " + _UNBOUND_UNRESOLVED + " ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 100)),),
        ).fetchall()
    return [dict(row) if hasattr(row, "keys") else {
        key: row[i] for i, key in enumerate(("id", "telegram_charge_id", "provider_charge_id", "amount",
                                            "currency", "provider_status", "processing_status", "created_at"))
    } for row in rows]
