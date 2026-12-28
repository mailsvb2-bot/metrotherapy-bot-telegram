from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from core.time_utils import utc_now
from services.db import db, tx
from services.engine_state import mark_payment_runtime_floor_in_conn
from services.payments.stars_linked_payload import MAX_TELEGRAM_PAYER
from services.payments.telegram_stars import (
    STARS_CURRENCY, STARS_PROVIDER, StarsPaymentError, lock_stars_payment_transition, parse_stars_payload,
)
from services.practice_token_lots import (
    finalize_payment_lot_refund,
    hold_payment_lot_for_refund,
    payment_lot,
    release_payment_lot_refund_hold,
)
from services.practice_tokens_wallet import get_wallet_in_conn, insert_ledger


class StarsRefundError(RuntimeError):
    pass



def _lock_refund_payment(conn: Any, charge_id: str) -> tuple[str, str]:
    try:
        return lock_stars_payment_transition(conn, charge_id)
    except StarsPaymentError as exc:
        raise StarsRefundError("stars_refund_payment_fact_missing") from exc


@dataclass(frozen=True)
class StarsRefundPlan:
    telegram_charge_id: str
    payment_user_id: int | None = None
    beneficiary_user_id: int = 0
    package_id: str = ""
    gift_token: str = ""
    tokens: int = 0
    status: str = "new"
    attempt: int = 0
    refundable: bool = False
    reason: str = ""
    telegram_payer_external_id: int | None = None

    @property
    def provider_payer_user_id(self) -> int:
        payer = self.telegram_payer_external_id if self.telegram_payer_external_id is not None else self.payment_user_id
        if type(payer) is not int or not 0 < payer <= MAX_TELEGRAM_PAYER:
            raise StarsRefundError("stars_refund_provider_payer_invalid")
        return payer

    @property
    def is_gift(self) -> bool:
        return bool(self.gift_token)


def _utc_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def _dict(row: Any | None) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {str(key): row[key] for key in row.keys()}
    raise TypeError("stars_refund_row_mapping_required")


def _refund_state_in_conn(conn: Any, charge_id: str) -> dict[str, Any]:
    return _dict(conn.execute(
        "SELECT * FROM telegram_stars_refunds WHERE telegram_charge_id=? LIMIT 1", (charge_id,),
    ).fetchone())


def _refund_state(charge_id: str) -> dict[str, Any]:
    with db() as conn:
        return _refund_state_in_conn(conn, charge_id)


def _provider_payer_for_payment(payment: dict[str, Any]) -> int | None:
    raw = payment.get("telegram_payer_external_id")
    if raw is None:
        if payment.get("user_id") is None or str(payment.get("payload") or "").lstrip().startswith("xtr:v3:"):
            raise StarsRefundError("stars_refund_provider_payer_missing")
        return None  # historical legacy charge used the authenticated payer as owner
    if type(raw) is not int or not 0 < raw <= MAX_TELEGRAM_PAYER:
        raise StarsRefundError("stars_refund_provider_payer_invalid")
    if payment.get("user_id") is not None and not payment.get("stars_fulfillment_admitted_at_utc"):
        raise StarsRefundError("stars_refund_linked_owner_not_admitted")
    return raw


def _verify_refund_identity(state: dict[str, Any], payment: dict[str, Any]) -> int | None:
    if not payment or state.get("payment_user_id") != payment.get("user_id"):
        raise StarsRefundError("stars_refund_payment_owner_conflict")
    payer = _provider_payer_for_payment(payment)
    if state.get("telegram_payer_external_id") != payer:
        raise StarsRefundError("stars_refund_provider_payer_conflict")
    if state.get("payment_user_id") is None and (
        state.get("beneficiary_user_id") is not None or state.get("gift_token")
        or state.get("package_id") or state.get("tokens_held")
    ):
        raise StarsRefundError("stars_refund_unbound_effect_conflict")
    return payer


def _state_plan(state: dict[str, Any]) -> StarsRefundPlan:
    status = str(state.get("status") or "new")
    charge_id = str(state.get("telegram_charge_id") or "")
    payer = _verify_refund_identity(state, _payment_record(charge_id))
    return StarsRefundPlan(
        telegram_charge_id=charge_id,
        payment_user_id=state.get("payment_user_id"),
        beneficiary_user_id=int(state.get("beneficiary_user_id") or 0),
        package_id=str(state.get("package_id") or ""),
        gift_token=str(state.get("gift_token") or ""),
        tokens=int(state.get("tokens_held") or 0),
        status=status,
        attempt=int(state.get("attempts") or 0),
        refundable=status in {"prepared", "provider_refunded"},
        reason="already_refunded" if status == "completed" else
            "provider_refund_unconfirmed" if status in {"provider_inflight", "provider_unknown"} else "resume_refund",
        telegram_payer_external_id=payer,
    )


def _delivery_pattern(charge_id: str) -> str:
    escaped = str(charge_id).replace("!", "!!").replace("%", "!%").replace("_", "!_")
    return f"premium_delivery:{STARS_PROVIDER}:{escaped}:%"


def _premium_refund_problem_in_conn(conn: Any, *, user_id: int, charge_id: str) -> str:
    prefix = _delivery_pattern(charge_id)
    delivered = conn.execute(
        """
        SELECT status
        FROM premium_delivery_outbox
        WHERE user_id=? AND idempotency_key LIKE ? ESCAPE '!'
          AND status NOT IN ('pending', 'refund_pending', 'cancelled')
        LIMIT 1
        """.strip(),
        (int(user_id), prefix),
    ).fetchone()
    consultation = conn.execute(
        """
        SELECT status
        FROM consultation_requests
        WHERE user_id=? AND provider=? AND provider_payment_id=?
          AND status NOT IN ('new', 'refund_pending', 'cancelled')
        LIMIT 1
        """.strip(),
        (int(user_id), STARS_PROVIDER, charge_id),
    ).fetchone()
    if delivered:
        if delivered["status"] in {"sending", "delivery_unknown"}:
            return "premium_delivery_unconfirmed"
        return "premium_content_already_delivered"
    if consultation:
        return "consultation_already_in_progress"
    return ""


def _premium_refund_problem(*, user_id: int, charge_id: str) -> str:
    with db() as conn:
        return _premium_refund_problem_in_conn(conn, user_id=user_id, charge_id=charge_id)


def _claim_refundable_side_effects(conn: Any, *, user_id: int, charge_id: str) -> str:
    """Freeze pending fulfilment and recheck after acquiring DB row locks."""
    prefix = _delivery_pattern(charge_id)
    conn.execute(
        """
        UPDATE premium_entitlements
        SET status='refund_pending', updated_at=CURRENT_TIMESTAMP
        WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='active'
        """.strip(),
        (int(user_id), STARS_PROVIDER, charge_id),
    )
    conn.execute(
        """
        UPDATE premium_delivery_outbox
        SET status='refund_pending', updated_at=CURRENT_TIMESTAMP
        WHERE user_id=? AND idempotency_key LIKE ? ESCAPE '!' AND status='pending'
        """.strip(),
        (int(user_id), prefix),
    )
    conn.execute(
        """
        UPDATE consultation_requests
        SET status='refund_pending', updated_at=CURRENT_TIMESTAMP
        WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='new'
        """.strip(),
        (int(user_id), STARS_PROVIDER, charge_id),
    )
    return _premium_refund_problem_in_conn(conn, user_id=user_id, charge_id=charge_id)


def _payment_record_in_conn(conn: Any, charge_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT user_id,payload,amount,currency,provider_status,processing_status,
               side_effects_done_at_utc,telegram_payer_external_id,stars_fulfillment_admitted_at_utc
        FROM payments WHERE telegram_charge_id=? LIMIT 1
        """.strip(),
        (charge_id,),
    ).fetchone()
    return _dict(row)


def _payment_record(charge_id: str) -> dict[str, Any]:
    with db() as conn:
        return _payment_record_in_conn(conn, charge_id)


def _charge_has_effect_in_conn(conn: Any, charge_id: str) -> bool:
    """Any exact effect, including independent referral bonuses, blocks charge-only recovery."""
    for table in (
        "gift_claims", "payment_token_grants", "practice_token_lots", "practice_ledger",
        "bonus_grants", "premium_entitlements", "consultation_requests",
    ):
        if conn.execute(
            f"SELECT 1 FROM {table} WHERE provider=? AND provider_payment_id=? LIMIT 1",  # nosec B608 - static table list
            (STARS_PROVIDER, charge_id),
        ).fetchone():
            return True
    # The historic outbox keys contain the exact escaped charge prefix. A
    # conservative match, even for an inconsistent partial row, blocks refund.
    return conn.execute(
        "SELECT 1 FROM premium_delivery_outbox WHERE idempotency_key LIKE ? ESCAPE '!' LIMIT 1",
        (_delivery_pattern(charge_id),),
    ).fetchone() is not None


def _charge_only_allowed_in_conn(conn: Any, charge_id: str, payment: dict[str, Any]) -> bool:
    return bool(payment and payment.get("provider_status") == "succeeded"
                and payment.get("processing_status") == "action_required"
                and not payment.get("side_effects_done_at_utc")
                and payment.get("currency") == STARS_CURRENCY and int(payment.get("amount") or 0) > 0
                and not _charge_has_effect_in_conn(conn, charge_id))


def _gift_refund_plan(
    *,
    charge_id: str,
    payment_user_id: int,
    package_id: str,
    gift_token: str,
) -> StarsRefundPlan:
    with db() as conn:
        gift = _dict(
            conn.execute(
                """
            SELECT status, package_id, recipient_user_id
            FROM gift_claims
            WHERE gift_token=? AND provider=? AND provider_payment_id=?
            LIMIT 1
            """.strip(),
                (gift_token, STARS_PROVIDER, charge_id),
            ).fetchone()
        )
    status = str(gift.get("status") or "")
    if status == "paid":
        return StarsRefundPlan(
            charge_id,
            payment_user_id=payment_user_id,
            package_id=package_id,
            gift_token=gift_token,
            refundable=True,
            reason="gift_unclaimed",
        )
    reason = "gift_already_claimed" if status == "claimed" else "gift_not_refundable"
    return StarsRefundPlan(
        charge_id,
        payment_user_id=payment_user_id,
        package_id=package_id,
        gift_token=gift_token,
        reason=reason,
    )


def _token_refund_plan(
    *,
    charge_id: str,
    payment_user_id: int,
    package_id: str,
    processing_status: str,
) -> StarsRefundPlan:
    with db() as conn:
        grant = _dict(
            conn.execute(
                """
                SELECT user_id, package_id, tokens_granted
                FROM payment_token_grants
                WHERE provider=? AND provider_payment_id=?
                LIMIT 1
                """.strip(),
                (STARS_PROVIDER, charge_id),
            ).fetchone()
        )
        lot = payment_lot(conn, provider=STARS_PROVIDER, provider_payment_id=charge_id)

    if not grant:
        return StarsRefundPlan(
            charge_id, payment_user_id=payment_user_id, package_id=package_id,
            refundable=processing_status == "action_required",
            reason="charged_without_entitlement" if processing_status == "action_required" else "payment_entitlement_not_settled",
        )

    beneficiary_user_id = int(grant.get("user_id") or 0)
    tokens = int(grant.get("tokens_granted") or 0)
    package_id = str(grant.get("package_id") or package_id)
    if not lot:
        return StarsRefundPlan(
            charge_id, payment_user_id=payment_user_id, beneficiary_user_id=beneficiary_user_id,
            package_id=package_id, tokens=tokens, reason="payment_token_provenance_unavailable",
        )
    lot_matches = (
        int(lot.get("user_id") or 0) == beneficiary_user_id
        and str(lot.get("package_id") or "") == package_id
        and int(lot.get("granted_tokens") or 0) == tokens
    )
    fully_available = (
        int(lot.get("refundable") or 0) == 1
        and int(lot.get("available_tokens") or 0) == tokens
        and int(lot.get("reserved_tokens") or 0) == 0
        and int(lot.get("used_tokens") or 0) == 0
        and int(lot.get("refund_held_tokens") or 0) == 0
        and int(lot.get("refunded_tokens") or 0) == 0
    )
    if not lot_matches or not fully_available:
        return StarsRefundPlan(
            charge_id, payment_user_id=payment_user_id, beneficiary_user_id=beneficiary_user_id,
            package_id=package_id, tokens=tokens, reason="purchased_practices_already_used_or_reserved",
        )

    premium_problem = _premium_refund_problem(user_id=beneficiary_user_id, charge_id=charge_id)
    return StarsRefundPlan(
        charge_id, payment_user_id=payment_user_id, beneficiary_user_id=beneficiary_user_id,
        package_id=package_id, tokens=tokens, refundable=not premium_problem,
        reason=premium_problem or "ready",
    )


def preview_stars_refund(telegram_charge_id: str) -> StarsRefundPlan:
    charge_id = str(telegram_charge_id or "").strip()
    if not charge_id:
        raise StarsRefundError("telegram_charge_id_required")
    state = _refund_state(charge_id)
    if state and str(state.get("status") or "") in {
        "prepared", "provider_inflight", "provider_unknown", "provider_refunded", "completed",
    }:
        return _state_plan(state)

    payment = _payment_record(charge_id)
    if not payment:
        return StarsRefundPlan(charge_id, reason="payment_not_found")

    payment_user_id = payment.get("user_id")
    payer = _provider_payer_for_payment(payment)
    if payment.get("currency") != STARS_CURRENCY:
        return StarsRefundPlan(charge_id, payment_user_id=payment_user_id, reason="not_a_stars_payment")
    if payment.get("provider_status") == "refunded":
        return StarsRefundPlan(charge_id, payment_user_id=payment_user_id, reason="provider_already_refunded")
    if payment.get("provider_status") != "succeeded":
        return StarsRefundPlan(charge_id, payment_user_id=payment_user_id, reason="payment_entitlement_not_settled")
    if payment_user_id is None:
        with db() as conn:
            allowed = _charge_only_allowed_in_conn(conn, charge_id, payment)
        return StarsRefundPlan(
            charge_id, payment_user_id=None, refundable=allowed, telegram_payer_external_id=payer,
            reason="charged_without_entitlement" if allowed else "payment_entitlement_not_settled",
        )

    order = None
    try:
        order = parse_stars_payload(str(payment.get("payload") or ""))
    except ValueError:
        pass
    if payer is not None and (
        order is None or order.telegram_payer_external_id != payer or order.buyer_user_id != payment_user_id
    ):
        raise StarsRefundError("stars_refund_linked_receipt_conflict")
    gift_token = order.gift_token if order is not None else ""
    package_id = order.package_id if order is not None else ""
    processing = str(payment.get("processing_status") or "")
    if gift_token:
        plan = _gift_refund_plan(
            charge_id=charge_id, payment_user_id=payment_user_id, package_id=package_id, gift_token=gift_token,
        )
    else:
        plan = _token_refund_plan(
            charge_id=charge_id, payment_user_id=payment_user_id, package_id=package_id,
            processing_status=processing,
        )
    if processing == "action_required":
        with db() as conn:
            allowed = _charge_only_allowed_in_conn(conn, charge_id, payment)
        if not plan.refundable and allowed:
            # A different charge's gift token must not be held or cancelled.
            plan = StarsRefundPlan(charge_id, payment_user_id=payment_user_id, refundable=True,
                                   reason="charged_without_entitlement")
        elif plan.reason == "charged_without_entitlement" and not allowed:
            plan = replace(plan, refundable=False, reason="payment_entitlement_not_settled")
    return replace(plan, telegram_payer_external_id=payer)


def prepare_stars_refund(telegram_charge_id: str, *, requested_by: int) -> StarsRefundPlan:
    plan = preview_stars_refund(telegram_charge_id)
    if plan.status in {"prepared", "provider_refunded", "completed"}:
        return plan
    if not plan.refundable:
        raise StarsRefundError(plan.reason or "refund_not_allowed")

    charge_id = plan.telegram_charge_id
    now = _utc_iso()
    prefix = _delivery_pattern(charge_id)

    with db() as conn:
        with tx(conn):
            refund_state, processing = _lock_refund_payment(conn, charge_id)
            # Do not let a preview of a failed grant race a payment retry.
            # The payment owner changes it to grant_pending under the same lock.
            if refund_state:
                raise StarsRefundError("refund_already_in_progress")
            if processing not in {"side_effects_done", "action_required"} or (
                plan.reason == "charged_without_entitlement" and processing != "action_required"
            ):
                raise StarsRefundError("payment_entitlement_not_settled")
            payment = _payment_record_in_conn(conn, charge_id)
            if (not payment or payment.get("user_id") != plan.payment_user_id
                    or _provider_payer_for_payment(payment) != plan.telegram_payer_external_id
                    or payment.get("provider_status") != "succeeded"):
                raise StarsRefundError("stars_refund_payment_owner_conflict")
            if plan.reason == "charged_without_entitlement" and not _charge_only_allowed_in_conn(conn, charge_id, payment):
                raise StarsRefundError("payment_entitlement_not_settled")
            existing = _dict(
                conn.execute(
                    "SELECT * FROM telegram_stars_refunds WHERE telegram_charge_id=?",
                    (charge_id,),
                ).fetchone()
            )
            existing_status = str(existing.get("status") or "")
            if existing_status and existing_status != "failed":
                raise StarsRefundError("refund_already_in_progress")
            attempt = int(existing.get("attempts") or 0) + 1
            if existing:
                _verify_refund_identity(existing, payment)
                claimed = conn.execute(
                    """
                    UPDATE telegram_stars_refunds
                    SET payment_user_id=?, telegram_payer_external_id=?, beneficiary_user_id=?, package_id=?, gift_token=?,
                        tokens_held=0, status='preparing', attempts=?, requested_by=?,
                        last_error='', updated_at=?
                    WHERE telegram_charge_id=? AND status='failed'
                    """.strip(),
                    (
                        plan.payment_user_id,
                        plan.telegram_payer_external_id,
                        plan.beneficiary_user_id or None,
                        plan.package_id,
                        plan.gift_token,
                        attempt,
                        int(requested_by),
                        now,
                        charge_id,
                    ),
                )
                if int(getattr(claimed, "rowcount", 0) or 0) <= 0:
                    raise StarsRefundError("refund_already_in_progress")
            else:
                conn.execute(
                    """
                    INSERT INTO telegram_stars_refunds(
                        telegram_charge_id, payment_user_id, telegram_payer_external_id, beneficiary_user_id,
                        package_id, gift_token, tokens_held, status, attempts,
                        requested_by, last_error, created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,0,'preparing',?,?, '',?,?)
                    """.strip(),
                    (
                        charge_id,
                        plan.payment_user_id,
                        plan.telegram_payer_external_id,
                        plan.beneficiary_user_id or None,
                        plan.package_id,
                        plan.gift_token,
                        attempt,
                        int(requested_by),
                        now,
                        now,
                    ),
                )

            if plan.beneficiary_user_id:
                side_effect_problem = _claim_refundable_side_effects(
                    conn, user_id=plan.beneficiary_user_id, charge_id=charge_id,
                )
                if side_effect_problem:
                    raise StarsRefundError(side_effect_problem)

            if plan.tokens:
                cursor = conn.execute(
                    """
                    UPDATE practice_wallets
                    SET available_tokens=available_tokens-?, updated_at=CURRENT_TIMESTAMP
                    WHERE user_id=? AND available_tokens>=?
                    """.strip(),
                    (plan.tokens, plan.beneficiary_user_id, plan.tokens),
                )
                if int(getattr(cursor, "rowcount", 0) or 0) <= 0:
                    raise StarsRefundError("refund_token_hold_failed")
                try:
                    hold_payment_lot_for_refund(
                        conn, provider=STARS_PROVIDER, provider_payment_id=charge_id, amount=plan.tokens
                    )
                except RuntimeError as exc:
                    raise StarsRefundError("refund_token_provenance_hold_failed") from exc
                wallet = get_wallet_in_conn(conn, plan.beneficiary_user_id)
                insert_ledger(
                    conn,
                    user_id=plan.beneficiary_user_id,
                    event_type="refund_hold",
                    amount=-plan.tokens,
                    balance_after=wallet.available_tokens,
                    reason="telegram_stars_refund_requested",
                    source="admin_refund",
                    package_id=plan.package_id,
                    provider=STARS_PROVIDER,
                    provider_payment_id=charge_id,
                    idempotency_key=f"stars_refund_hold:{charge_id}:{attempt}",
                )

            if plan.gift_token:
                cursor = conn.execute(
                    "UPDATE gift_claims SET status='refund_pending' WHERE gift_token=? AND status='paid' AND provider=? AND provider_payment_id=?",
                    (plan.gift_token, STARS_PROVIDER, charge_id),
                )
                if int(getattr(cursor, "rowcount", 0) or 0) <= 0:
                    raise StarsRefundError("gift_refund_hold_failed")

            conn.execute(
                """
                UPDATE telegram_stars_refunds
                SET tokens_held=?, status='prepared', updated_at=?
                WHERE telegram_charge_id=? AND status='preparing'
                """.strip(),
                (plan.tokens, now, charge_id),
            )
    return preview_stars_refund(charge_id)


def claim_stars_refund_attempt(telegram_charge_id: str, *, attempt: int) -> StarsRefundPlan:
    """Exclusive provider-call admission for one existing prepared attempt."""
    charge_id = str(telegram_charge_id or "").strip()
    if type(attempt) is not int or attempt <= 0:
        raise StarsRefundError("stars_refund_attempt_invalid")
    with db() as conn:
        with tx(conn):
            _lock_refund_payment(conn, charge_id)
            state = _refund_state_in_conn(conn, charge_id)
            payment = _payment_record_in_conn(conn, charge_id)
            _verify_refund_identity(state, payment)
            if (state.get("beneficiary_user_id") is None and not state.get("gift_token")
                    and not _charge_only_allowed_in_conn(conn, charge_id, payment)):
                raise StarsRefundError("payment_entitlement_not_settled")
            updated = conn.execute(
                "UPDATE telegram_stars_refunds SET status='provider_inflight',updated_at=? "
                "WHERE telegram_charge_id=? AND status='prepared' AND attempts=?",
                (_utc_iso(), charge_id, attempt),
            )
            if int(updated.rowcount) != 1:
                raise StarsRefundError("stars_refund_provider_attempt_unavailable")
            mark_payment_runtime_floor_in_conn(conn)
    return preview_stars_refund(charge_id)


def mark_stars_refund_provider_unknown(telegram_charge_id: str, *, attempt: int, error: str) -> StarsRefundPlan:
    charge_id = str(telegram_charge_id or "").strip()
    with db() as conn:
        with tx(conn):
            _lock_refund_payment(conn, charge_id)
            state = _refund_state_in_conn(conn, charge_id)
            _verify_refund_identity(state, _payment_record_in_conn(conn, charge_id))
            if state.get("attempts") != attempt:
                raise StarsRefundError("stars_refund_attempt_conflict")
            if state.get("status") == "provider_inflight":
                updated = conn.execute(
                    "UPDATE telegram_stars_refunds SET status='provider_unknown',last_error=?,updated_at=? "
                    "WHERE telegram_charge_id=? AND status='provider_inflight' AND attempts=?",
                    (str(error)[:500], _utc_iso(), charge_id, attempt),
                )
                if int(updated.rowcount) != 1:
                    raise StarsRefundError("stars_refund_attempt_conflict")
            elif state.get("status") not in {"provider_unknown","provider_refunded","completed"}:
                raise StarsRefundError("stars_refund_attempt_conflict")
    return preview_stars_refund(charge_id)


def cancel_prepared_stars_refund(
    telegram_charge_id: str, *, error: str, attempt: int | None = None,
) -> StarsRefundPlan:
    """Release only a never-dispatched hold, or a definite negative ACK for its exact attempt."""
    charge_id = str(telegram_charge_id or "").strip()
    with db() as conn:
        with tx(conn):
            _lock_refund_payment(conn, charge_id)
            state = _refund_state_in_conn(conn, charge_id)
            _verify_refund_identity(state, _payment_record_in_conn(conn, charge_id))
            current_attempt = int(state.get("attempts") or 0)
            status = str(state.get("status") or "")
            if attempt is None:
                if status != "prepared":
                    raise StarsRefundError("stars_refund_attempt_conflict")
            elif type(attempt) is not int or attempt != current_attempt or status != "provider_inflight":
                # Provider_unknown is intentionally not cancellable based on
                # a timeout, stale failure, or another operator's attempt.
                raise StarsRefundError("stars_refund_attempt_conflict")
            updated = conn.execute(
                "UPDATE telegram_stars_refunds SET tokens_held=0,status='failed',last_error=?,updated_at=? "
                "WHERE telegram_charge_id=? AND status=? AND attempts=?",
                (str(error or "provider_refund_failed")[:500], _utc_iso(), charge_id, status, current_attempt),
            )
            if int(updated.rowcount) != 1:
                raise StarsRefundError("stars_refund_attempt_conflict")
            user_id = int(state.get("beneficiary_user_id") or 0)
            tokens = int(state.get("tokens_held") or 0)
            gift_token = str(state.get("gift_token") or "")
            prefix = _delivery_pattern(charge_id)
            if tokens and user_id:
                conn.execute(
                    "UPDATE practice_wallets SET available_tokens=available_tokens+?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                    (tokens,user_id),
                )
                try:
                    release_payment_lot_refund_hold(
                        conn, provider=STARS_PROVIDER, provider_payment_id=charge_id, amount=tokens,
                    )
                except RuntimeError as exc:
                    raise StarsRefundError("refund_token_provenance_release_failed") from exc
                wallet = get_wallet_in_conn(conn, user_id)
                insert_ledger(
                    conn, user_id=user_id, event_type="refund_release", amount=tokens,
                    balance_after=wallet.available_tokens, reason="telegram_stars_refund_provider_failed",
                    source="admin_refund", package_id=str(state.get("package_id") or ""),
                    provider=STARS_PROVIDER, provider_payment_id=charge_id,
                    idempotency_key=f"stars_refund_release:{charge_id}:{current_attempt}",
                )
            if user_id:
                conn.execute(
                    "UPDATE premium_entitlements SET status='active',updated_at=CURRENT_TIMESTAMP "
                    "WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='refund_pending'",
                    (user_id, STARS_PROVIDER, charge_id),
                )
                conn.execute(
                    "UPDATE premium_delivery_outbox SET status='pending',updated_at=CURRENT_TIMESTAMP "
                    "WHERE user_id=? AND idempotency_key LIKE ? ESCAPE '!' AND status='refund_pending'",
                    (user_id, prefix),
                )
                conn.execute(
                    "UPDATE consultation_requests SET status='new',updated_at=CURRENT_TIMESTAMP "
                    "WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='refund_pending'",
                    (user_id, STARS_PROVIDER, charge_id),
                )
            if gift_token:
                gift = conn.execute(
                    "UPDATE gift_claims SET status='paid' WHERE gift_token=? AND status='refund_pending' "
                    "AND provider=? AND provider_payment_id=?",
                    (gift_token, STARS_PROVIDER, charge_id),
                )
                if int(gift.rowcount) != 1:
                    raise StarsRefundError("stars_gift_refund_release_conflict")
    return preview_stars_refund(charge_id)


def mark_stars_refund_provider_succeeded(telegram_charge_id: str, *, attempt: int) -> StarsRefundPlan:
    charge_id = str(telegram_charge_id or "").strip()
    now = _utc_iso()
    with db() as conn:
        with tx(conn):
            _lock_refund_payment(conn, charge_id)
            state = _refund_state_in_conn(conn, charge_id)
            _verify_refund_identity(state, _payment_record_in_conn(conn, charge_id))
            if type(attempt) is not int or state.get("attempts") != attempt:
                raise StarsRefundError("stars_refund_attempt_conflict")
            if state.get("status") in {"provider_inflight", "provider_unknown"}:
                updated = conn.execute(
                    "UPDATE telegram_stars_refunds SET status='provider_refunded',"
                    "provider_refunded_at=COALESCE(provider_refunded_at,?),last_error='',updated_at=? "
                    "WHERE telegram_charge_id=? AND attempts=? AND status IN ('provider_inflight','provider_unknown')",
                    (now, now, charge_id, attempt),
                )
                if int(updated.rowcount) != 1:
                    raise StarsRefundError("stars_refund_attempt_conflict")
            elif state.get("status") not in {"provider_refunded","completed"}:
                raise StarsRefundError("stars_refund_attempt_conflict")
    return preview_stars_refund(charge_id)


def complete_stars_refund(telegram_charge_id: str) -> StarsRefundPlan:
    charge_id = str(telegram_charge_id or "").strip()
    now = _utc_iso()
    with db() as conn:
        with tx(conn):
            _lock_refund_payment(conn, charge_id)
            state = _refund_state_in_conn(conn, charge_id)
            _verify_refund_identity(state, _payment_record_in_conn(conn, charge_id))
            status = str(state.get("status") or "")
            if status != "completed":
                if status != "provider_refunded":
                    raise StarsRefundError("provider_refund_not_confirmed")
                if state.get("beneficiary_user_id") is None and not state.get("gift_token") and _charge_has_effect_in_conn(conn, charge_id):
                    raise StarsRefundError("stars_charge_only_refund_effect_conflict")
                user_id = int(state.get("beneficiary_user_id") or 0)
                tokens = int(state.get("tokens_held") or 0)
                attempt = int(state.get("attempts") or 0)
                gift_token = str(state.get("gift_token") or "")
                prefix = _delivery_pattern(charge_id)
                if tokens and user_id:
                    conn.execute(
                        "UPDATE practice_wallets SET refunded_tokens=refunded_tokens+?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                        (tokens,user_id),
                    )
                    try:
                        finalize_payment_lot_refund(
                            conn, provider=STARS_PROVIDER, provider_payment_id=charge_id, amount=tokens,
                        )
                    except RuntimeError as exc:
                        raise StarsRefundError("refund_token_provenance_finalize_failed") from exc
                    wallet = get_wallet_in_conn(conn, user_id)
                    insert_ledger(
                        conn, user_id=user_id, event_type="refund_finalize", amount=0,
                        balance_after=wallet.available_tokens, reason="telegram_stars_refunded",
                        source="admin_refund", package_id=str(state.get("package_id") or ""),
                        provider=STARS_PROVIDER, provider_payment_id=charge_id,
                        idempotency_key=f"stars_refund_finalize:{charge_id}:{attempt}",
                    )
                if user_id:
                    conn.execute(
                        "UPDATE premium_entitlements SET status='revoked',updated_at=CURRENT_TIMESTAMP "
                        "WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='refund_pending'",
                        (user_id, STARS_PROVIDER, charge_id),
                    )
                    conn.execute(
                        "UPDATE premium_delivery_outbox SET status='cancelled',updated_at=CURRENT_TIMESTAMP "
                        "WHERE user_id=? AND idempotency_key LIKE ? ESCAPE '!' AND status='refund_pending'",
                        (user_id, prefix),
                    )
                    conn.execute(
                        "UPDATE consultation_requests SET status='cancelled',updated_at=CURRENT_TIMESTAMP "
                        "WHERE user_id=? AND provider=? AND provider_payment_id=? AND status='refund_pending'",
                        (user_id, STARS_PROVIDER, charge_id),
                    )
                if gift_token:
                    gift = conn.execute(
                        "UPDATE gift_claims SET status='refunded' WHERE gift_token=? AND status='refund_pending' "
                        "AND provider=? AND provider_payment_id=?",
                        (gift_token, STARS_PROVIDER, charge_id),
                    )
                    if int(gift.rowcount) != 1:
                        raise StarsRefundError("stars_gift_refund_finalize_conflict")
                conn.execute(
                    "UPDATE payments SET provider_status='refunded',processing_status='refunded',"
                    "processing_error='',problem='',reconciled_at=? WHERE telegram_charge_id=?",
                    (now, charge_id),
                )
                updated = conn.execute(
                    "UPDATE telegram_stars_refunds SET status='completed',completed_at=COALESCE(completed_at,?),"
                    "last_error='',updated_at=? WHERE telegram_charge_id=? AND status='provider_refunded' AND attempts=?",
                    (now, now, charge_id, attempt),
                )
                if int(updated.rowcount) != 1:
                    raise StarsRefundError("stars_refund_attempt_conflict")
    return _state_plan(_refund_state(charge_id))


def refund_plan_text(plan: StarsRefundPlan) -> str:
    labels = {
        "ready": "готов к возврату",
        "gift_unclaimed": "подарок не активирован",
        "charged_without_entitlement": "оплата есть, доступ не начислен",
        "resume_refund": "возврат уже начат",
        "already_refunded": "возврат уже завершён",
        "payment_not_found": "платёж не найден",
        "not_a_stars_payment": "это не платёж Stars",
        "provider_already_refunded": "Telegram уже отметил платёж возвращённым",
        "gift_already_claimed": "подарок уже активирован",
        "gift_not_refundable": "подарок нельзя вернуть автоматически",
        "payment_entitlement_not_settled": "начисление платежа ещё не завершено",
        "purchased_practices_already_used_or_reserved": "часть именно этого пакета уже использована или зарезервирована",
        "payment_token_provenance_unavailable": "для старого платежа нет доказуемого происхождения практик; нужна ручная проверка",
        "premium_content_already_delivered": "премиальный материал уже доставлен",
        "premium_delivery_unconfirmed": "отправка премиального материала начата; результат не подтверждён",
        "provider_refund_unconfirmed": "вызов возврата уже начат; требуется подтверждение Telegram",
        "consultation_already_in_progress": "заявка на консультацию уже обрабатывается",
    }
    reason = labels.get(plan.reason, plan.reason or "неизвестно")
    return (
        "Возврат Telegram Stars\n\n"
        f"charge_id: {plan.telegram_charge_id}\n"
        f"покупатель: {plan.payment_user_id or '-'}\n"
        f"пакет: {plan.package_id or '-'}\n"
        f"практик к отзыву: {plan.tokens}\n"
        f"статус: {plan.status}\n"
        f"проверка: {reason}"
    )
