from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
from dataclasses import dataclass
from functools import partial
from secrets import token_hex
from typing import Any

from aiogram.types import LabeledPrice, Message, User

from core.time_utils import utc_now
from services.accounts import identity as account_identity
from services.db import db, tx
from services.engine_state import mark_payment_runtime_floor_in_conn
from services.events import log_event
from services.gift_claims import (
    create_gift_checkout_token,
    is_gift_token,
    mark_gift_paid,
    normalize_gift_token,
)
from services.payments.stars_linked_payload import MAX_TELEGRAM_PAYER, parse_linked_stars_payload
from services.practice_package_prices import telegram_stars_price
from services.practice_token_contract import (
    PracticePackage,
    package_by_id,
    telegram_stars_enabled,
)
from services.practice_tokens import grant_tokens_for_payment
from services.premium_entitlements import grant_premium_entitlements_for_payment

log = logging.getLogger(__name__)

STARS_CURRENCY = "XTR"
STARS_PROVIDER = "telegram_stars"
_PAYLOAD_PREFIX = "xtr:v1"


class StarsPaymentError(RuntimeError):
    pass


class StarsLinkedAccountUnavailable(StarsPaymentError):
    """The legacy invoice cannot safely express this payer/account binding."""


STARS_LINKED_ACCOUNT_UNAVAILABLE_TEXT = (
    "Оплата Telegram Stars для этого связанного профиля временно недоступна. "
    "Новый платёж не будет принят. Обратитесь в /paysupport."
)


def require_stars_legacy_checkout_account(payer_user_id: int) -> None:
    """Prevent v1/v2 invoices from crediting a detached messenger-id wallet.

    Never remap already charged historical receipts. While the legacy invoice
    payload carries one id only, a linked different account cannot be admitted.
    """
    payer_id = int(payer_user_id)
    try:
        binding = account_identity.read_account_identity_binding("telegram", str(payer_id), legacy_user_id=payer_id)
    except (sqlite3.Error, OSError, account_identity.AccountIdentitySnapshotUnavailable) as exc:
        raise StarsPaymentError("stars_identity_lookup_failed") from exc
    if binding.account_id is None:
        if binding.legacy_status is None or binding.legacy_status == "active":
            return
    elif binding.account_id == payer_id and binding.status == "active":
        return
    raise StarsLinkedAccountUnavailable("stars_linked_account_unavailable")


def private_stars_invoice_buyer(message: Message, *, payer_user: User | None = None) -> int:
    """Bind the payer to the human in the private chat, never a keyboard's author.

    For a callback the caller supplies CallbackQuery.from_user. A direct
    message may use its own human sender, but an absent/bot sender or a chat
    not belonging to that actor cannot create an invoice.
    """
    actor = payer_user if payer_user is not None else getattr(message, "from_user", None)
    if actor is None or getattr(actor, "is_bot", None) is not False:
        raise StarsPaymentError("stars_buyer_missing")
    buyer = getattr(actor, "id", None)
    if type(buyer) is not int or not 0 < buyer <= MAX_TELEGRAM_PAYER:
        raise StarsPaymentError("stars_buyer_missing")
    chat = getattr(message, "chat", None)
    if getattr(chat, "type", None) != "private" or getattr(chat, "id", None) != buyer:
        raise StarsPaymentError("stars_buyer_private_chat_required")
    return buyer


@dataclass(frozen=True)
class StarsOrder:
    buyer_user_id: int
    package_id: str
    amount_xtr: int
    gift_token: str = ""
    invoice_reference: str = ""
    telegram_payer_external_id: int | None = None

    @property
    def payer_user_id(self) -> int:
        return self.telegram_payer_external_id if self.telegram_payer_external_id is not None else self.buyer_user_id

    @property
    def is_gift(self) -> bool:
        return bool(self.gift_token)


@dataclass(frozen=True)
class StarsPaymentResult:
    completed: bool
    duplicate: bool
    package_id: str
    gift_token: str = ""
    wallet_balance: int | None = None
    premium_outbox_created: int = 0
    consultation_request_created: bool = False
    refund_status: str = ""


def _utc_iso() -> str:
    return utc_now().replace(microsecond=0).isoformat()


def stars_invoice_measurement_enabled() -> bool:
    # v2 is readable with the feature disabled; do not emit v2 until the
    # deployed rollback floor can also settle its outstanding invoices.
    return os.getenv("TELEGRAM_STARS_UNIQUE_INVOICES_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def build_stars_payload(*, buyer_user_id: int, package_id: str, gift_token: str = "", unique_invoice: bool = False) -> str:
    buyer_id = int(buyer_user_id)
    if buyer_id <= 0:
        raise ValueError("stars_buyer_user_id_required")
    package = package_by_id(package_id)
    if not package.public:
        raise ValueError("stars_package_not_public")
    amount_xtr = telegram_stars_price(package.package_id)

    token = normalize_gift_token(gift_token)
    if token and not is_gift_token(token):
        raise ValueError("stars_gift_token_invalid")
    kind = "g" if token else "p"
    parts = ["xtr:v2" if unique_invoice else _PAYLOAD_PREFIX, kind, str(buyer_id), package.package_id, str(amount_xtr)]
    if token:
        parts.append(token)
    if unique_invoice:
        parts.append(token_hex(12))
    payload = ":".join(parts)
    if len(payload.encode("utf-8")) > 128:
        raise ValueError("stars_invoice_payload_too_long")
    return payload


def parse_stars_payload(payload: str | None) -> StarsOrder:
    unmodified = payload or ""
    if isinstance(unmodified, str) and unmodified.startswith("xtr:v3:"):
        linked = parse_linked_stars_payload(unmodified)
        return StarsOrder(
            buyer_user_id=linked.canonical_account_id, package_id=linked.package_id,
            amount_xtr=linked.amount_xtr, gift_token=linked.gift_token,
            invoice_reference=linked.invoice_reference, telegram_payer_external_id=linked.telegram_payer_external_id,
        )
    raw = str(payload or "").strip()
    parts = raw.split(":")
    if len(parts) < 2 or parts[0:2] not in (["xtr", "v1"], ["xtr", "v2"]):
        raise ValueError("stars_invoice_payload_invalid")
    invoice_reference = ""
    if parts[1] == "v2":
        if len(parts) not in {7, 8} or not re.fullmatch(r"[a-f0-9]{24}", parts[-1]):
            raise ValueError("stars_invoice_payload_invalid")
        invoice_reference = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        parts.pop()
    if len(parts) not in {6, 7}:
        raise ValueError("stars_invoice_payload_invalid")
    kind = parts[2]
    if kind not in {"p", "g"}:
        raise ValueError("stars_invoice_kind_invalid")
    try:
        buyer_user_id = int(parts[3])
        amount_xtr = int(parts[5])
    except (TypeError, ValueError) as exc:
        raise ValueError("stars_invoice_numeric_field_invalid") from exc
    if buyer_user_id <= 0:
        raise ValueError("stars_buyer_user_id_invalid")
    if amount_xtr <= 0 or amount_xtr > 100_000:
        raise ValueError("stars_amount_invalid")

    package = package_by_id(parts[4])
    if not package.public:
        raise ValueError("stars_package_not_public")
    token = normalize_gift_token(parts[6] if len(parts) == 7 else "")
    if kind == "g":
        if not token or not is_gift_token(token):
            raise ValueError("stars_gift_token_invalid")
    elif token or len(parts) != 6:
        raise ValueError("stars_invoice_payload_invalid")
    return StarsOrder(
        buyer_user_id=buyer_user_id,
        package_id=package.package_id,
        amount_xtr=amount_xtr,
        gift_token=token,
        invoice_reference=invoice_reference,
    )



def _exact_legacy_order(payload: str) -> StarsOrder:
    order = parse_stars_payload(payload)
    if order.telegram_payer_external_id is not None:
        raise ValueError("stars_linked_checkout_unavailable")
    parts = payload.split(":")
    version = parts[1] if len(parts) >= 2 else ""
    canonical = ["xtr", version, "g" if order.is_gift else "p",
                 str(order.buyer_user_id), order.package_id, str(order.amount_xtr)]
    if order.is_gift:
        canonical.append(order.gift_token)
    if version == "v2":
        canonical.append(parts[-1])
    if version not in {"v1", "v2"} or ":".join(canonical) != payload:
        raise ValueError("stars_invoice_payload_invalid")
    return order

def _gift_claim_problem(order: StarsOrder, *, pre_checkout: bool) -> str:
    if not order.is_gift:
        return ""
    with db() as conn:
        row = conn.execute(
            """
            SELECT buyer_user_id, package_id, status
            FROM gift_claims
            WHERE gift_token=?
            LIMIT 1
            """.strip(),
            (order.gift_token,),
        ).fetchone()
    if row is None:
        return "stars_gift_not_found"
    buyer = int(row["buyer_user_id"] if hasattr(row, "keys") else row[0])
    package_id = str(row["package_id"] if hasattr(row, "keys") else row[1])
    status = str(row["status"] if hasattr(row, "keys") else row[2])
    if buyer != order.buyer_user_id:
        return "stars_gift_buyer_mismatch"
    if package_id != order.package_id:
        return "stars_gift_package_mismatch"
    allowed_statuses = {"created"} if pre_checkout else {"created", "paid", "claiming", "claimed"}
    if status not in allowed_statuses:
        return "stars_gift_not_payable"
    return ""


def validate_stars_order(
    *,
    payload: str | None,
    user_id: int,
    currency: str | None,
    total_amount: int | None,
    pre_checkout: bool,
) -> StarsOrder:
    # The feature flag controls creation and pre-checkout of *new* invoices.
    # A successful_payment update is proof that Telegram has already charged the
    # user, so it must remain processable after a rollout flag/config change.
    if pre_checkout and not telegram_stars_enabled():
        raise ValueError("stars_payments_disabled")
    if str(currency or "").strip().upper() != STARS_CURRENCY:
        raise ValueError("stars_currency_invalid")
    order = _exact_legacy_order(payload or "") if pre_checkout else parse_stars_payload(payload)
    if type(user_id) is not int or not 0 < user_id <= MAX_TELEGRAM_PAYER or user_id != order.payer_user_id:
        raise ValueError("stars_buyer_mismatch")
    if type(total_amount) is not int:
        raise ValueError("stars_amount_invalid")
    amount = total_amount
    if amount != order.amount_xtr:
        raise ValueError("stars_amount_mismatch")
    if pre_checkout and telegram_stars_price(order.package_id) != order.amount_xtr:
        raise ValueError("stars_invoice_price_stale")
    if pre_checkout:
        # Reader compatibility does not authorize or emit v3 invoices.
        require_stars_legacy_checkout_account(user_id)
    gift_problem = _gift_claim_problem(order, pre_checkout=pre_checkout)
    if gift_problem:
        raise ValueError(gift_problem)
    return order


def validate_stars_pre_checkout(
    *,
    payload: str | None,
    user_id: int,
    currency: str | None,
    total_amount: int | None,
) -> str | None:
    try:
        validate_stars_order(
            payload=payload,
            user_id=user_id,
            currency=currency,
            total_amount=total_amount,
            pre_checkout=True,
        )
    except StarsLinkedAccountUnavailable as exc:
        log.warning("Telegram Stars pre-checkout rejected: user_id=%s reason=%s", user_id, exc)
        return STARS_LINKED_ACCOUNT_UNAVAILABLE_TEXT
    except (StarsPaymentError, ValueError) as exc:
        log.warning("Telegram Stars pre-checkout rejected: user_id=%s reason=%s", user_id, exc)
        return "Не удалось проверить покупку. Обновите список пакетов и попробуйте снова."
    return None


async def send_stars_invoice(
    message: Message,
    *,
    package_id: str,
    as_gift: bool = False,
    payer_user: User | None = None,
) -> str:
    if not telegram_stars_enabled():
        raise StarsPaymentError("stars_payments_disabled")
    buyer_user_id = private_stars_invoice_buyer(message, payer_user=payer_user)
    require_stars_legacy_checkout_account(buyer_user_id)
    package: PracticePackage = package_by_id(package_id)
    if not package.public:
        raise StarsPaymentError("stars_package_not_public")

    gift_token = ""
    if as_gift:
        gift_token = create_gift_checkout_token(
            buyer_user_id=buyer_user_id,
            package_id=package.package_id,
            source_platform="telegram",
        )
    payload = build_stars_payload(
        buyer_user_id=buyer_user_id,
        package_id=package.package_id,
        gift_token=gift_token,
        unique_invoice=stars_invoice_measurement_enabled(),
    )
    order = parse_stars_payload(payload)
    reserve_invoice_measurement(order)
    description = package.description
    if as_gift:
        description = f"Подарок: {package.description} Получатель активирует пакет по универсальной ссылке."

    await message.answer_invoice(
        title=package.title[:32],
        description=description[:255],
        payload=payload,
        # Native Stars invoices must not carry an external provider account.
        # Omitting the optional field matches aiogram's reference Stars flow.
        currency=STARS_CURRENCY,
        prices=[LabeledPrice(label=package.title[:32], amount=order.amount_xtr)],
        start_parameter=f"xtr_{package.package_id}"[:64],
    )
    log_event(
        buyer_user_id,
        "telegram_stars_invoice_created",
        {
            "package_id": package.package_id,
            "gift": bool(as_gift),
            "amount_xtr": order.amount_xtr,
        },
    )
    return gift_token


def reserve_invoice_measurement(order: StarsOrder) -> None:
    """Optional first-party evidence is frozen before the payable invoice leaves the bot."""
    if order.invoice_reference:
        from services.growth_conversion_hub import reserve_stars_invoice_measurement
        reserve_stars_invoice_measurement(user_id=order.buyer_user_id, invoice_reference=order.invoice_reference)


def _payment_row(charge_id: str) -> dict[str, Any]:
    with db() as conn:
        row = conn.execute(
            """
            SELECT user_id, telegram_charge_id, payload, amount, currency,
                   processing_status, side_effects_done_at_utc
            FROM payments
            WHERE telegram_charge_id=?
            LIMIT 1
            """.strip(),
            (charge_id,),
        ).fetchone()
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {str(key): row[key] for key in row.keys()}
    return {
        "user_id": row[0],
        "telegram_charge_id": row[1],
        "payload": row[2],
        "amount": row[3],
        "currency": row[4],
        "processing_status": row[5],
        "side_effects_done_at_utc": row[6],
    }


def lock_stars_payment_transition(conn: Any, charge_id: str) -> tuple[str, str]:
    """Serialize payment validation and refund admission on the existing payment row.

    Read the refund state in a separate statement after acquiring the row lock:
    PostgreSQL READ COMMITTED then sees a concurrent completed refund.
    SQLite already serializes writes in the transaction.
    """
    conn.execute(
        "UPDATE payments SET processing_status=processing_status WHERE telegram_charge_id=?",
        (charge_id,),
    )
    row = conn.execute(
        """
        SELECT p.provider_status, p.processing_status, r.status AS refund_status
        FROM payments p LEFT JOIN telegram_stars_refunds r ON r.telegram_charge_id=p.telegram_charge_id
        WHERE p.telegram_charge_id=?
        """.strip(),
        (charge_id,),
    ).fetchone()
    if row is None:
        raise StarsPaymentError("stars_payment_fact_missing")
    provider, processing, refund = (row["provider_status"], row["processing_status"], row["refund_status"])
    if provider == "refunded" or processing == "refunded":
        return "completed", str(processing or "")
    refund_state = str(refund or "")
    return (refund_state if refund_state in {"preparing", "prepared", "provider_inflight", "provider_unknown", "provider_refunded", "completed"} else ""), str(processing or "")


def _require_stars_grant(conn: Any, *, charge_id: str, order: StarsOrder) -> None:
    refund_state, _ = lock_stars_payment_transition(conn, charge_id)
    if refund_state:
        raise StarsPaymentError("stars_refund_in_progress")
    row = conn.execute(
        "SELECT user_id,telegram_payer_external_id FROM payments WHERE telegram_charge_id=?", (charge_id,),
    ).fetchone()
    if row is None or row["user_id"] != order.buyer_user_id or row["telegram_payer_external_id"] != order.telegram_payer_external_id:
        raise StarsPaymentError("stars_unbound_fulfillment_not_admitted")
    if order.telegram_payer_external_id is not None:
        admitted = conn.execute(
            "SELECT stars_fulfillment_admitted_at_utc FROM payments WHERE telegram_charge_id=?", (charge_id,),
        ).fetchone()
        if not admitted or not admitted["stars_fulfillment_admitted_at_utc"]:
            raise StarsPaymentError("stars_unbound_fulfillment_not_admitted")
        # Never route a historically admitted charge to a new identity. A
        # retired/missing canonical account requires recovery, not recreation.
        active = conn.execute(
            "UPDATE accounts SET status=status WHERE account_id=? AND status='active'", (order.buyer_user_id,),
        )
        if int(active.rowcount) != 1:
            raise StarsPaymentError("stars_admitted_account_unavailable")
    if order.is_gift:
        # Fence the exact existing gift in the same transaction as the
        # payment guard and gift owner write. A second charged invoice cannot
        # retarget a paid gift through the legacy upsert.
        gift = conn.execute(
            "UPDATE gift_claims SET status=status WHERE gift_token=? AND buyer_user_id=? AND package_id=? "
            "AND ((status='created' AND COALESCE(provider,'')='' AND COALESCE(provider_payment_id,'')='') "
            "OR (status IN ('paid','claiming','claimed') AND provider=? AND provider_payment_id=?))",
            (order.gift_token, order.buyer_user_id, order.package_id, STARS_PROVIDER, charge_id),
        )
        if int(gift.rowcount) != 1:
            raise StarsPaymentError("stars_gift_payment_conflict")


def _refund_replay_result(status: str) -> StarsPaymentResult:
    return StarsPaymentResult(completed=False, duplicate=True, package_id="", refund_status=status)


def _locked_receipt_row(
    conn: Any, *, charge_id: str, payer_user_id: int, payload: str,
    amount: int, currency: str, provider_charge_id: str,
) -> Any:
    """Compare every immutable fact while holding the existing payment lock.

    A missing provider identifier may be enriched once only after the other
    fields match exactly. A later absence or a different nonempty identifier
    is a conflict, not a reason to overwrite the captured receipt.
    """
    row = conn.execute(
        """
        SELECT user_id,telegram_payer_external_id,stars_fulfillment_admitted_at_utc,
               provider_charge_id,payload,amount,currency
        FROM payments WHERE telegram_charge_id=?
        """.strip(),
        (charge_id,),
    ).fetchone()
    if row is None:
        raise StarsPaymentError("stars_payment_fact_missing")
    raw_payer = row["telegram_payer_external_id"]
    actual_payer = raw_payer if raw_payer is not None else row["user_id"]
    if actual_payer != payer_user_id:
        raise StarsPaymentError("stars_payment_payer_conflict" if raw_payer is not None else "stars_payment_user_conflict")
    if row["payload"] != payload:
        raise StarsPaymentError("stars_payment_payload_conflict")
    if row["amount"] != amount:
        raise StarsPaymentError("stars_payment_amount_conflict")
    if row["currency"] != currency:
        raise StarsPaymentError("stars_payment_currency_conflict")
    saved_provider = row["provider_charge_id"]
    if saved_provider not in (None, "") and saved_provider != provider_charge_id:
        raise StarsPaymentError("stars_payment_provider_charge_conflict")
    if saved_provider in (None, "") and provider_charge_id:
        updated = conn.execute(
            "UPDATE payments SET provider_charge_id=? WHERE telegram_charge_id=? "
            "AND (provider_charge_id IS NULL OR provider_charge_id='')",
            (provider_charge_id, charge_id),
        )
        if int(updated.rowcount) != 1:
            raise StarsPaymentError("stars_payment_provider_charge_conflict")
    return row


def _classify_receipt(
    *, payload: str, payer_user_id: int, amount: int, currency: str, private_chat: bool,
) -> tuple[StarsOrder | None, str]:
    if private_chat is not True:
        return None, "stars_receipt_private_chat_required"
    try:
        # Never classify a padded or unknown payload as a legacy owner.
        order = parse_stars_payload(payload) if payload.startswith("xtr:v3:") else _exact_legacy_order(payload)
    except ValueError:
        return None, "stars_receipt_owner_unproven"
    if order.payer_user_id != payer_user_id:
        return None, "stars_receipt_payer_mismatch"
    if amount != order.amount_xtr or currency != STARS_CURRENCY:
        return None, "stars_receipt_amount_or_currency_mismatch"
    return order, ""


def _admit_linked_receipt_in_conn(conn: Any, *, charge_id: str, order: StarsOrder) -> str:
    """Return a stable denial or atomically bind the owner under the charge lock.

    The initial payment row has NULL owner and exact authenticated payer. A
    failed current mapping/gift check is committed as a terminal rejection in
    the same transaction. An unexpected database error rolls back, permitting
    a retry before any decision or side effect exists.
    """
    if not account_identity.lock_verified_account_identity(
        conn, account_id=order.buyer_user_id, platform="telegram",
        external_user_id=str(order.payer_user_id),
    ):
        return "stars_linked_account_changed_before_fulfillment"
    if order.is_gift:
        gift = conn.execute(
            "UPDATE gift_claims SET status=status WHERE gift_token=? AND buyer_user_id=? AND package_id=? "
            "AND status='created' AND COALESCE(provider,'')='' AND COALESCE(provider_payment_id,'')=''",
            (order.gift_token, order.buyer_user_id, order.package_id),
        )
        if int(gift.rowcount) != 1:
            return "stars_linked_gift_payment_conflict"
    claimed = conn.execute(
        "UPDATE payments SET user_id=?,stars_fulfillment_admitted_at_utc=?,processing_status='grant_pending' "
        "WHERE telegram_charge_id=? AND user_id IS NULL AND telegram_payer_external_id=? "
        "AND stars_fulfillment_admitted_at_utc IS NULL AND processing_status='grant_pending'",
        (order.buyer_user_id, _utc_iso(), charge_id, order.payer_user_id),
    )
    if int(claimed.rowcount) != 1:
        raise StarsPaymentError("stars_linked_admission_cas_failed")
    return ""


def _record_received_payment_fact(
    *,
    user_id: int,
    charge_id: str,
    provider_charge_id: str,
    payload: str,
    amount: int,
    currency: str,
    private_chat: bool = True,
) -> str:
    """Store the authenticated charged fact and permanent rejection atomically.

    A new invalid or unsupported invoice never receives a guessed account.
    The actual raw actor is durable, but only in the charge-scoped field.
    Existing historical legacy ownership is not reinterpreted or rewritten.
    """
    if type(user_id) is not int or not 0 < user_id <= MAX_TELEGRAM_PAYER:
        raise StarsPaymentError("stars_payment_payer_invalid")
    if type(amount) is not int:
        raise StarsPaymentError("stars_amount_invalid")
    if type(currency) is not str or type(payload) is not str or type(provider_charge_id) is not str:
        raise StarsPaymentError("stars_receipt_fact_invalid")
    now = _utc_iso()
    normalized_currency = currency
    order, rejection = _classify_receipt(
        payload=payload, payer_user_id=user_id, amount=amount,
        currency=normalized_currency, private_chat=private_chat,
    )
    linked = order is not None and order.telegram_payer_external_id is not None
    raw_required = bool(rejection or linked)
    raw = json.dumps(
        {
            "provider": STARS_PROVIDER,
            "received": True,
            "amount": amount,
            "currency": normalized_currency,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with db() as conn:
        with tx(conn):
            inserted = conn.execute(
                """
                INSERT OR IGNORE INTO payments(
                    user_id, telegram_charge_id, provider_charge_id, payload,
                    amount, currency, created_at, provider_status,
                    provider_event_id, provider_raw, reconciled_at, problem,
                    processing_status, processing_error, telegram_payer_external_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """.strip(),
                (
                    None if raw_required else user_id,
                    charge_id,
                    provider_charge_id or None,
                    payload,
                    amount,
                    normalized_currency,
                    now,
                    "succeeded",
                    charge_id,
                    raw,
                    now,
                    rejection,
                    "action_required" if rejection else "grant_pending",
                    rejection,
                    user_id if raw_required else None,
                ),
            )

            refund_state, _ = lock_stars_payment_transition(conn, charge_id)
            if raw_required and int(inserted.rowcount) == 1:
                mark_payment_runtime_floor_in_conn(conn)
            row = _locked_receipt_row(
                conn, charge_id=charge_id, payer_user_id=user_id, payload=payload,
                amount=amount, currency=normalized_currency, provider_charge_id=provider_charge_id,
            )
            # No re-admission of a previously rejected fact, including a B1
            # quarantine. A first valid linked charge is admitted only within
            # its original insert/lock transaction.
            unbound = row["user_id"] is None
            if order is not None and linked and not rejection and not refund_state:
                if int(inserted.rowcount) == 1:
                    rejection = _admit_linked_receipt_in_conn(conn, charge_id=charge_id, order=order)
                    if rejection:
                        updated = conn.execute(
                            "UPDATE payments SET processing_status='action_required',processing_error=?,problem=? "
                            "WHERE telegram_charge_id=? AND user_id IS NULL AND telegram_payer_external_id=? "
                            "AND stars_fulfillment_admitted_at_utc IS NULL",
                            (rejection, rejection, charge_id, user_id),
                        )
                        if int(updated.rowcount) != 1:
                            raise StarsPaymentError("stars_linked_rejection_cas_failed")
                    else:
                        unbound = False
                elif not unbound and (row["user_id"] != order.buyer_user_id
                        or row["telegram_payer_external_id"] != user_id
                        or not row["stars_fulfillment_admitted_at_utc"]):
                    raise StarsPaymentError("stars_linked_admission_conflict")
                # If an unexpected prior unbound grant_pending fact exists,
                # fail closed rather than converting it into a new admission.
            elif not rejection and row["telegram_payer_external_id"] is not None:
                unbound = True

    # Raise after the transaction commits; an already captured payment cannot
    # disappear by raising its business-validation failure inside the lock.
    if refund_state:
        return refund_state
    if rejection or unbound:
        raise StarsPaymentError("stars_unbound_receipt_requires_linked_reader")
    return ""


def _record_validated_payment_fact(
    *,
    order: StarsOrder,
    charge_id: str,
    provider_charge_id: str,
    payload: str,
    amount: int,
) -> str:
    now = _utc_iso()
    raw = json.dumps(
        {
            "provider": STARS_PROVIDER,
            "package_id": order.package_id,
            "gift": order.is_gift,
            "amount_xtr": order.amount_xtr,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    with db() as conn:
        with tx(conn):
            refund_state, _ = lock_stars_payment_transition(conn, charge_id)
            if refund_state:
                return refund_state
            row = _locked_receipt_row(
                conn, charge_id=charge_id, payer_user_id=order.payer_user_id,
                payload=payload, amount=amount, currency=STARS_CURRENCY,
                provider_charge_id=provider_charge_id,
            )
            if (row["user_id"] != order.buyer_user_id
                    or row["telegram_payer_external_id"] != order.telegram_payer_external_id
                    or (order.telegram_payer_external_id is not None and not row["stars_fulfillment_admitted_at_utc"])):
                raise StarsPaymentError("stars_unbound_fulfillment_not_admitted")
            conn.execute(
                """
                UPDATE payments
                SET provider_status='succeeded', provider_event_id=?, provider_raw=?,
                    reconciled_at=?, problem='', processing_error='',
                    processing_status=CASE
                        WHEN side_effects_done_at_utc IS NOT NULL THEN processing_status
                        ELSE 'grant_pending'
                    END
                WHERE telegram_charge_id=?
                """.strip(),
                (charge_id, raw, now, charge_id),
            )
    row = _payment_row(charge_id)
    if not row:
        raise StarsPaymentError("stars_payment_fact_missing")
    if int(row.get("user_id") or 0) != order.buyer_user_id:
        raise StarsPaymentError("stars_payment_user_conflict")
    if str(row.get("payload") or "") != payload:
        raise StarsPaymentError("stars_payment_payload_conflict")
    if int(row.get("amount") or 0) != int(amount):
        raise StarsPaymentError("stars_payment_amount_conflict")
    if str(row.get("currency") or "").upper() != STARS_CURRENCY:
        raise StarsPaymentError("stars_payment_currency_conflict")

    return ""


def _mark_payment_done(charge_id: str, *, order: StarsOrder) -> bool:
    """Commit first completion and its local paid event exactly once."""
    now = _utc_iso()
    with db() as conn:
        with tx(conn):
            _require_stars_grant(conn, charge_id=charge_id, order=order)
            updated = conn.execute(
                """
                UPDATE payments
                SET processing_status='side_effects_done',
                    granted_at_utc=COALESCE(granted_at_utc, ?),
                    side_effects_done_at_utc=COALESCE(side_effects_done_at_utc, ?),
                    processing_error='', problem='', provider_status='succeeded',
                    reconciled_at=?
                WHERE telegram_charge_id=? AND side_effects_done_at_utc IS NULL
                """.strip(),
                (now, now, now, charge_id),
            )
            if int(updated.rowcount) != 1:
                return False
            log_event(
                order.buyer_user_id,
                "telegram_stars_paid",
                {"package_id": order.package_id, "gift": order.is_gift,
                 "amount_xtr": order.amount_xtr, "charge_id": charge_id},
                conn=conn,
            )
            return True


def _mark_payment_error(charge_id: str, exc: BaseException) -> str:
    message = f"{type(exc).__name__}:{str(exc)}"[:500]
    with db() as conn:
        with tx(conn):
            refund_state, _ = lock_stars_payment_transition(conn, charge_id)
            if refund_state:
                return refund_state
            conn.execute(
                """
                UPDATE payments
                SET processing_status='action_required', processing_error=?, problem=?
                WHERE telegram_charge_id=? AND side_effects_done_at_utc IS NULL
                """.strip(),
                (message, message, charge_id),
            )

    return ""


def _record_completed_conversion(order: StarsOrder, charge_id: str) -> None:
    """Record a local, gross fulfilled purchase, never a provider dispatch."""
    if order.telegram_payer_external_id is not None:
        return  # no linked attribution without separately proven consent
    try:
        from services.growth_conversion_hub import record_payment_conversion_dry_run_safe
    except ImportError:
        return
    # The canonical outbox retains user_id for privacy deletion; it needs
    # only a deterministic opaque purchase reference, not the charge token
    # or the invoice payload (which may contain a private gift link).
    from services.growth_unit_economics import payment_kind_safe

    reference = hashlib.sha256(charge_id.encode("utf-8")).hexdigest()
    kind = payment_kind_safe(user_id=order.buyer_user_id, provider=STARS_PROVIDER, payment_id=charge_id)
    record_payment_conversion_dry_run_safe(
        source_platform=STARS_PROVIDER,
        source_event="payment.succeeded",
        external_event_id=f"xtr:{reference}",
        user_id=order.buyer_user_id,
        amount_minor=order.amount_xtr,
        currency=STARS_CURRENCY,
        gift=order.is_gift,
        stars_invoice_reference=order.invoice_reference,
        payload={
            "package_id": order.package_id,
            "provider_status": "succeeded",
            "gift_token_present": order.is_gift,
            "purchase_kind": kind,
        },
    )


def record_successful_stars_payment(
    *,
    user_id: int,
    payload: str,
    total_amount: int,
    currency: str,
    telegram_charge_id: str,
    provider_charge_id: str = "",
    private_chat: bool = True,
) -> StarsPaymentResult:
    charge_id = telegram_charge_id
    if type(charge_id) is not str or not charge_id or not charge_id.strip():
        raise StarsPaymentError("stars_charge_id_missing")
    if type(user_id) is not int or not 0 < user_id <= MAX_TELEGRAM_PAYER:
        raise StarsPaymentError("stars_payment_payer_invalid")
    if type(total_amount) is not int:
        raise StarsPaymentError("stars_amount_invalid")
    if type(payload) is not str or type(provider_charge_id) is not str or type(currency) is not str:
        raise StarsPaymentError("stars_receipt_fact_invalid")
    normalized_payload = payload
    normalized_provider_charge = provider_charge_id
    normalized_amount = total_amount

    refund_state = _record_received_payment_fact(
        user_id=user_id,
        charge_id=charge_id,
        provider_charge_id=normalized_provider_charge,
        payload=normalized_payload,
        amount=normalized_amount,
        currency=currency,
        private_chat=private_chat,
    )
    if refund_state:
        return _refund_replay_result(refund_state)
    try:
        order = validate_stars_order(
            payload=normalized_payload,
            user_id=int(user_id),
            currency=currency,
            total_amount=normalized_amount,
            pre_checkout=False,
        )
    except ValueError as exc:
        refund_state = _mark_payment_error(charge_id, exc)
        if refund_state:
            return _refund_replay_result(refund_state)
        raise StarsPaymentError("stars_successful_payment_validation_failed") from exc

    refund_state = _record_validated_payment_fact(
        order=order,
        charge_id=charge_id,
        provider_charge_id=normalized_provider_charge,
        payload=normalized_payload,
        amount=normalized_amount,
    )
    if refund_state:
        return _refund_replay_result(refund_state)
    existing = _payment_row(charge_id)
    if existing.get("processing_status") == "refunded":
        return _refund_replay_result("completed")
    if existing.get("side_effects_done_at_utc"):
        # A previous optional analytics write may have failed. Replay the
        # exact business fact through the same idempotent conversion owner.
        _record_completed_conversion(order, charge_id)
        return StarsPaymentResult(
            completed=True,
            duplicate=True,
            package_id=order.package_id,
            gift_token=order.gift_token,
        )

    guard = partial(_require_stars_grant, charge_id=charge_id, order=order)
    try:
        if order.is_gift:
            mark_gift_paid(
                gift_token=order.gift_token,
                buyer_user_id=order.buyer_user_id,
                package_id=order.package_id,
                provider=STARS_PROVIDER,
                provider_payment_id=charge_id,
                source_platform="telegram",
                payment_guard=guard,
            )
            wallet_balance = None
            premium_outbox = 0
            consultation_created = False
        else:
            _inserted, wallet, _ledger_id = grant_tokens_for_payment(
                provider=STARS_PROVIDER,
                provider_payment_id=charge_id,
                user_id=order.buyer_user_id,
                package_id=order.package_id,
                source="telegram_successful_payment",
                payment_guard=guard,
                canonical_owner=order.telegram_payer_external_id is not None,
            )
            premium = grant_premium_entitlements_for_payment(
                provider=STARS_PROVIDER,
                provider_payment_id=charge_id,
                user_id=order.buyer_user_id,
                package_id=order.package_id,
                source="telegram_successful_payment",
                fallback_platform="telegram",
                payment_guard=guard,
                canonical_owner=order.telegram_payer_external_id is not None,
                canonical_route_required=order.telegram_payer_external_id is not None,
            )
            wallet_balance = int(wallet.available_tokens)
            premium_outbox = int(premium.outbox_created)
            consultation_created = bool(premium.consultation_request_created)
        completed_first = _mark_payment_done(charge_id, order=order)
    except (RuntimeError, ValueError, sqlite3.Error) as exc:
        refund_state = _mark_payment_error(charge_id, exc)
        if refund_state:
            return _refund_replay_result(refund_state)
        log.exception("Telegram Stars post-payment processing failed: charge_id=%s", charge_id)
        raise StarsPaymentError("stars_post_payment_processing_failed") from exc

    _record_completed_conversion(order, charge_id)
    if not completed_first:
        return StarsPaymentResult(
            completed=True,
            duplicate=True,
            package_id=order.package_id,
            gift_token=order.gift_token,
        )
    return StarsPaymentResult(
        completed=True,
        duplicate=False,
        package_id=order.package_id,
        gift_token=order.gift_token,
        wallet_balance=wallet_balance,
        premium_outbox_created=premium_outbox,
        consultation_request_created=consultation_created,
    )
