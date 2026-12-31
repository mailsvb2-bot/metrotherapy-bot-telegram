from __future__ import annotations

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, TYPE_CHECKING

from core.time_utils import normalize_utc_iso
from services.db import db
from services.events import log_runtime_event
from services.growth_conversion_event_bridge_core import bounded_start_attribution, parse_event_meta, trusted_start_attribution
from services.growth_conversion_hub_core import (
    build_dry_run_conversion,
    format_conversion_hub_report,
    normalize_attribution,
    payment_conversion_type,
    stable_json,
)
from services.migrations._helpers import table_exists

if TYPE_CHECKING:
    from services.growth_unit_economics import VerifiedReceiptMoney

log = logging.getLogger(__name__)

_PERIOD_DAYS: dict[str, int | None] = {
    "today": 0,
    "week": 7,
    "month": 30,
    "all": None,
}


@dataclass(frozen=True)
class ConversionEnqueueResult:
    inserted: bool
    idempotency_key: str
    row_id: int = 0
    error: str = ""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def normalize_period(period: str | None) -> str:
    value = str(period or "today").strip().lower()
    return value if value in _PERIOD_DAYS else "today"


def _period_start(period: str) -> str | None:
    normalized = normalize_period(period)
    if normalized == "today":
        now = _utc_now()
        return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).isoformat()
    days = _PERIOD_DAYS.get(normalized)
    if days is None:
        return None
    return (_utc_now() - timedelta(days=int(days))).isoformat()


def ensure_schema(conn: Any) -> None:
    if not table_exists(conn, "growth_conversion_outbox"):
        raise RuntimeError("growth_conversion_outbox_schema_not_migrated")


def _conversion_time(item: dict[str, Any]) -> str:
    # First-party bridge backfill keeps the original event day. Provider
    # purchase evidence is recorded at fulfillment, never at an untrusted
    # payload date. Old rows are not rewritten.
    if item["source_event"] in {"audio_listened", "demo_ack", "sub_menu_open", "funnel_start_command", "payment_started"} and item["external_event_id"].startswith("events:"):
        raw = str(item["payload"].get("event_created_at") or "")
        try:
            timestamp = datetime.fromisoformat(raw)
            return timestamp.replace(tzinfo=timezone.utc).isoformat() if timestamp.tzinfo is None else timestamp.astimezone(timezone.utc).isoformat()
        except ValueError:
            # Unknown historical timestamps belong only in the all-time
            # aggregate, not today's or another invented reporting period.
            return ""
    return _utc_now().isoformat()


def _insert_dry_run_item(conn: Any, item: dict[str, Any], *, stars_invoice_reference: str = "",
                         payment_owner: bool = False, event_bridge_owner: bool = False) -> ConversionEnqueueResult:
    ensure_schema(conn)
    receipt = item["measurement_receipt"]
    if item["conversion_type"] in {"bot_start", "payment_started"} and not event_bridge_owner:
        raise ValueError("conversion_requires_canonical_event_bridge")
    if item["conversion_type"] == "bot_start" and not receipt:
        raise ValueError("bot_start_requires_verified_receipt")
    if receipt and item["conversion_type"] in {"demo_ack", "tariff_open", "bot_start", "payment_started"} and not event_bridge_owner:
        # The canonical event bridge maps actual events and their latest entry;
        # a generic caller can log a dry-run diagnostic, not measured progress.
        item = {**item, "measurement_receipt": "", "attribution": {}}
        receipt = ""
    if receipt and item["conversion_type"] in {"payment_success", "gift_paid"}:
        # A registered visit proves consent, not that money was received.
        # Only the existing fulfilled-payment bridge may claim a paid cohort.
        canonical_payment = {}
        if payment_owner and item["source_event"] in {"payment.succeeded", "succeeded"}:
            if item["source_platform"] == "yookassa" and table_exists(conn, "yookassa_checkout_quotes"):
                quote = conn.execute(
                    "SELECT amount_minor,currency,gift_token_digest FROM yookassa_checkout_quotes "
                    "WHERE provider_payment_id=? AND user_id=?",
                    (item["external_event_id"], item["user_id"]),
                ).fetchone()
                if (quote and int(quote[0]) == item["amount_minor"] and quote[1] == item["currency"]
                        and bool(quote[2]) == (item["conversion_type"] == "gift_paid")):
                    canonical_payment = _quote_attribution(conn, payment_id=item["external_event_id"],
                                                           user_id=item["user_id"]) or {}
            elif item["source_platform"] == "telegram_stars" and item["currency"] == "XTR":
                canonical_payment = _stars_invoice_attribution(
                    conn, user_id=item["user_id"], invoice_reference=stars_invoice_reference)
        if (canonical_payment.get("measurement_receipt") != receipt
                or normalize_attribution(canonical_payment) != item["attribution"]):
            item = {**item, "measurement_receipt": "", "attribution": {}}
            receipt = ""
    if receipt and item["source_platform"] == "telegram_stars" and not payment_owner:
        canonical_invoice = _stars_invoice_attribution(
            conn, user_id=item["user_id"], invoice_reference=stars_invoice_reference,
        )
        if (canonical_invoice.get("measurement_receipt") != receipt
                or normalize_attribution(canonical_invoice) != item["attribution"]):
            item = {**item, "measurement_receipt": "", "attribution": {}}
            receipt = ""
    if receipt:
        proof = conn.execute(
            "SELECT meta,source,correlation_id FROM events WHERE user_id=? "
            "AND correlation_id=? AND name='funnel_start_command' LIMIT 1",
            (item["user_id"], receipt),
        ).fetchone()
        canonical = trusted_start_attribution(proof[0], source=proof[1], correlation_id=proof[2]) if proof else {}
        if (canonical.get("measurement_receipt") != receipt
                or normalize_attribution(canonical) != item["attribution"]
                or (item["source_platform"] != "yookassa" and proof[1] !=
                    ("telegram" if item["source_platform"] == "telegram_stars" else item["source_platform"]))):
            item = {**item, "measurement_receipt": "", "attribution": {}}
    elif item["attribution"].get("measurement_scope") == "first_party_link_v2":
        # A caller cannot turn a label into a verified conversion.
        item = {**item, "attribution": {}}
    if item["conversion_type"] == "bot_start" and not receipt:
        raise ValueError("bot_start_requires_verified_receipt")
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO growth_conversion_outbox(
            conversion_type, source_platform, source_event, external_event_id,
            user_id, amount_minor, currency, attribution_json, payload_json,
            target_provider, mode, status, dispatch_allowed, idempotency_key, created_at, measurement_scope, measurement_receipt
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """.strip(),
        (
            item["conversion_type"],
            item["source_platform"],
            item["source_event"],
            item["external_event_id"],
            item["user_id"],
            item["amount_minor"],
            item["currency"],
            stable_json(dict(item["attribution"])),
            stable_json(dict(item["payload"])),
            item["target_provider"],
            item["mode"],
            item["status"],
            1 if item["dispatch_allowed"] else 0,
            item["idempotency_key"],
            _conversion_time(item),
            item["attribution"].get("measurement_scope", ""),
            item["measurement_receipt"],
        ),
    )
    inserted = int(getattr(cursor, "rowcount", 0) or 0) > 0
    row = conn.execute(
        "SELECT id FROM growth_conversion_outbox WHERE idempotency_key=? LIMIT 1",
        (item["idempotency_key"],),
    ).fetchone()
    row_id = int(row["id"] if hasattr(row, "keys") else row[0]) if row is not None else 0
    return ConversionEnqueueResult(
        inserted=inserted,
        idempotency_key=str(item["idempotency_key"]),
        row_id=row_id,
    )


def enqueue_conversion_dry_run_tx(
    conn: Any,
    *,
    conversion_type: str,
    source_platform: Any,
    source_event: Any,
    external_event_id: Any,
    user_id: Any = 0,
    amount_minor: Any = 0,
    currency: Any = "RUB",
    attribution: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    target_provider: Any = "none",
    stars_invoice_reference: str = "",
    event_bridge_owner: bool = False,
) -> ConversionEnqueueResult:
    item = build_dry_run_conversion(
        conversion_type=conversion_type,
        source_platform=source_platform,
        source_event=source_event,
        external_event_id=external_event_id,
        user_id=user_id,
        amount_minor=amount_minor,
        currency=currency,
        attribution=attribution,
        payload=payload,
        target_provider=target_provider,
    )
    return _insert_dry_run_item(conn, item, stars_invoice_reference=stars_invoice_reference,
                                event_bridge_owner=event_bridge_owner)


def enqueue_conversion_dry_run(
    *,
    conversion_type: str,
    source_platform: Any,
    source_event: Any,
    external_event_id: Any,
    user_id: Any = 0,
    amount_minor: Any = 0,
    currency: Any = "RUB",
    attribution: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    target_provider: Any = "none",
) -> ConversionEnqueueResult:
    with db() as conn:
        return enqueue_conversion_dry_run_tx(
            conn,
            conversion_type=conversion_type,
            source_platform=source_platform,
            source_event=source_event,
            external_event_id=external_event_id,
            user_id=user_id,
            amount_minor=amount_minor,
            currency=currency,
            attribution=attribution,
            payload=payload,
            target_provider=target_provider,
        )


def _failed_enqueue_result(
    exc: BaseException,
    *,
    source_platform: str,
    source_event: str,
    external_event_id: str,
) -> ConversionEnqueueResult:
    log.warning(
        "Growth conversion dry-run enqueue skipped: source=%s event=%s external_event_id=%s error=%s",
        source_platform,
        source_event,
        external_event_id,
        type(exc).__name__,
    )
    return ConversionEnqueueResult(
        inserted=False,
        idempotency_key="",
        error=f"{type(exc).__name__}:{exc}",
    )


def _measurement_declined_since(
    conn: Any, *, user_id: int, platform: str,
    after_event_id: int | None = None, issued: datetime | None = None,
) -> bool:
    from services.accounts.identity import is_known_retired_account_in_conn

    # Once the account owner has retired a source, its receipts no longer
    # establish current marketing consent. Historical purchase facts remain.
    if is_known_retired_account_in_conn(conn, user_id):
        return True
    # Canonical acquisition resets are explicitly marked in the start event.
    # Previous Telegram entry used the legacy event writer (source=NULL), but
    # retained platform and explicit decline in metadata. Read those veto-only
    # markers as well: they cannot authorize any attribution or rewrite history.
    query = (
        "SELECT meta,source,name FROM events WHERE user_id=? AND "
        "((name='funnel_start_command' AND (source=? OR COALESCE(source,'')='')) OR name='growth_measurement_withdrawn') "
    )
    if after_event_id is not None:
        rows = conn.execute(query + "AND id>? AND meta LIKE ? LIMIT 1001",
                            (user_id, platform, after_event_id, '%"measurement_declined"%')).fetchall()
    elif issued is not None:
        # A YooKassa quote has only second precision; an explicit reset in that
        # same second is ambiguous and therefore vetoes later attribution.
        rows = conn.execute(query + "AND REPLACE(SUBSTR(COALESCE(created_at,''),1,19),' ','T')>=? AND meta LIKE ? LIMIT 1001",
                            (user_id, platform, issued.isoformat()[:19], '%"measurement_declined"%')).fetchall()
    else:
        return True
    # Do not depend on JSON serialization whitespace. A malformed or excessive
    # reset history cannot authorize attaching a later purchase.
    if len(rows) > 1000:
        return True
    for row in rows:
        meta = parse_event_meta(row[0])
        if row[2] == "funnel_start_command" and not row[1]:
            # Unidentified explicit reset evidence is ambiguous: veto rather
            # than attach a campaign. A resolved other-channel veto remains
            # scoped to that channel, never suppresses this one.
            recorded = meta.get("platform")
            if recorded in ("telegram", "vk", "max") and recorded != platform:
                continue
        if not meta or ("measurement_declined" in meta and meta["measurement_declined"] is not False):
            return True
    return False


def _quote_attribution(conn: Any, *, payment_id: str, user_id: int) -> dict[str, Any] | None:
    """Verified payments use first-party consent before the immutable quote.
    Legacy payments have no authoritative quote timestamp (return None).
    A new quote without proof deliberately returns empty attribution.
    """
    if not table_exists(conn, "yookassa_checkout_quotes"):
        return None
    quote = conn.execute(
        "SELECT user_id,created_at,source FROM yookassa_checkout_quotes WHERE provider_payment_id=?",
        (payment_id,),
    ).fetchone()
    if quote is None:
        return None
    if int(quote[0]) != int(user_id) or not quote[1]:
        return {}
    try:
        issued = datetime.fromisoformat(normalize_utc_iso(quote[1]))
    except (TypeError, ValueError):
        return {}
    latest = conn.execute(
        """SELECT meta, source, correlation_id, created_at FROM events
           WHERE user_id=? AND COALESCE(NULLIF(name,''), event,'') IN ('funnel_start_command','growth_measurement_withdrawn')
           AND REPLACE(SUBSTR(COALESCE(created_at,''),1,19),' ','T')<=?
           AND REPLACE(SUBSTR(COALESCE(created_at,''),1,19),' ','T')>=?
           ORDER BY id DESC LIMIT 1""",
        (user_id, issued.isoformat()[:19], (issued-timedelta(days=30)).isoformat()[:19]),
    ).fetchone()
    if latest is None or _measurement_declined_since(conn, user_id=user_id, platform=str(quote[2]), issued=issued):
        return {}
    # Quote time alone has second precision; unlike an event-linked native
    # invoice, it cannot prove ordering within the same second.
    return bounded_start_attribution(
        latest[0], source=latest[1], correlation_id=latest[2], created_at=latest[3],
        platform=str(quote[2]), observed_at=issued, require_consent=True, allow_same_second=False,
    )


def _stars_invoice_key(invoice_reference: str) -> str:
    if re.fullmatch(r"[a-f0-9]{64}", invoice_reference):
        return f"stars-invoice:{invoice_reference}"
    return ""


def _stars_payment_account_matches(conn: Any, user_id: int) -> bool:
    # Stars currently grants to the Telegram buyer ID; do not attach another
    # canonical account's campaign if its Telegram identity was linked elsewhere.
    # This is read-only and does not create, relink or merge payment accounts.
    from services.accounts.identity import is_known_retired_account_in_conn

    row = conn.execute(
        "SELECT account_id FROM account_channel_identities WHERE platform='telegram' AND external_user_id=?",
        (str(user_id),),
    ).fetchone()
    return row is not None and int(row[0]) == user_id and not is_known_retired_account_in_conn(conn, user_id)


def reserve_stars_invoice_measurement(*, user_id: int, invoice_reference: str) -> None:
    """Capture only the current confirmed local consent before the native invoice is exposed.

    A random invoice identity prevents a later campaign or consent decline from
    claiming a previously created invoice. No charge ID, gift link, or invoice
    payload is stored here. Payment and fulfilment do not depend on analytics.
    """
    key = _stars_invoice_key(invoice_reference)
    if not key:
        return
    try:
        with db() as conn:
            if not _stars_payment_account_matches(conn, user_id):
                return
            now = _utc_now()
            latest = conn.execute(
                """SELECT meta,source,correlation_id,created_at FROM events
                   WHERE user_id=? AND COALESCE(NULLIF(name,''),event,'') IN ('funnel_start_command','growth_measurement_withdrawn')
                   ORDER BY id DESC LIMIT 1""",
                (user_id,),
            ).fetchone()
            proof = bounded_start_attribution(
                latest[0], source=latest[1], correlation_id=latest[2], created_at=latest[3],
                platform="telegram", observed_at=now, require_consent=True,
            ) if latest else {}
            if not proof.get("measurement_receipt"):
                return  # declined/no current consent: do not store a marketing reservation
            log_runtime_event(
                user_id, event_type="stars_invoice_measurement", source="telegram",
                correlation_id=key, payload={"receipt": proof.get("measurement_receipt", "")},
                conn=conn, strict=True,
            )
    except (sqlite3.Error, OSError):
        log.warning("Stars invoice measurement unavailable; invoice remains payable")
    except (RuntimeError, TypeError, ValueError):
        log.warning("Stars invoice measurement evidence rejected; invoice remains payable")


def _stars_invoice_attribution(conn: Any, *, user_id: int, invoice_reference: str) -> dict[str, Any]:
    key = _stars_invoice_key(invoice_reference)
    if not key or not _stars_payment_account_matches(conn, user_id):
        return {}
    # A duplicate or missing reservation is ambiguous and must never acquire
    # measurement attribution. Verify the original canonical start still exists
    # for the same actor/channel (privacy deletion also removes the proof).
    rows = conn.execute(
        "SELECT id,meta,created_at FROM events WHERE user_id=? AND name='stars_invoice_measurement' "
        "AND source='telegram' AND correlation_id=? LIMIT 2",
        (user_id, key),
    ).fetchall()
    if len(rows) != 1 or _measurement_declined_since(
        conn, user_id=user_id, platform="telegram", after_event_id=int(rows[0][0]),
    ):
        return {}
    receipt = parse_event_meta(rows[0][1]).get("receipt", "")
    if not re.fullmatch(r"growth-measurement:[a-f0-9]{64}", str(receipt)):
        return {}
    original = conn.execute(
        "SELECT meta,source,correlation_id,created_at FROM events WHERE id<? AND user_id=? "
        "AND name='funnel_start_command' AND source='telegram' AND correlation_id=? LIMIT 2",
        (rows[0][0], user_id, receipt),
    ).fetchall()
    if len(original) != 1:
        return {}
    return bounded_start_attribution(
        original[0][0], source=original[0][1], correlation_id=original[0][2], created_at=original[0][3],
        platform="telegram", observed_at=rows[0][2], require_consent=True,
    )


def verified_payment_projection(conn: Any, projection: dict[str, Any], *, as_of: datetime,
                                money: list[VerifiedReceiptMoney] | None = None) -> tuple[bool, datetime | None]:
    """Read back a measured purchase from the existing fulfilled-payment owner.

    The opaque Stars charge reference is matched locally; raw charge/invoice
    material never leaves this read. Historical fulfilled gross outcomes remain
    distinct from net revenue/refunds, which belong to unit economics.
    """
    import hashlib

    from services.growth_conversion_event_bridge_core import canonical_evidence_time

    from services.growth_unit_economics import _base_rows, _classified, _capture_is_verified, _net_capture, VerifiedReceiptMoney

    platform = projection["source_platform"]
    user_id = int(projection["user_id"])
    external_id = projection["external_event_id"]
    gift = projection["conversion_type"] == "gift_paid"
    if (projection["source_event"] not in {"payment.succeeded", "succeeded"}
            or platform not in {"yookassa", "telegram_stars"}):
        return False, None
    rows = _base_rows(conn, user_id, cohort=True)
    if rows is None:
        return False, None
    candidates = [
        row for row in _classified(rows)
        if row["provider"] == platform and isinstance(row["purchase_id"], str) and (
            row["purchase_id"] if platform == "yookassa" else
            "xtr:" + hashlib.sha256(row["purchase_id"].encode("utf-8")).hexdigest()
        ) == external_id
    ]
    if len(candidates) != 1:
        return False, None
    fact = candidates[0]
    if (not _capture_is_verified(fact, as_of)
            or fact["amount"] != projection["amount_minor"]
            or fact["currency"] != projection["currency"]
            or bool(fact["gift"]) != gift or bool(fact["own_package"]) == gift):
        return False, None
    if platform == "yookassa":
        quote = conn.execute(
            "SELECT amount_minor,currency,gift_token_digest,created_at FROM yookassa_checkout_quotes "
            "WHERE provider_payment_id=? AND user_id=?", (external_id, user_id),
        ).fetchone()
        if (not quote or quote[0] != fact["amount"] or quote[1] != fact["currency"]
                or bool(quote[2]) != gift):
            return False, None
        proof = _quote_attribution(conn, payment_id=external_id, user_id=user_id) or {}
        # The immutable database quote timestamp is canonical UTC even when
        # PostgreSQL/SQLite represent TIMESTAMP without a zone.
        try:
            issued = canonical_evidence_time(normalize_utc_iso(quote[3]))
        except (ValueError, TypeError):
            issued = None
    else:
        from services.payments.telegram_stars import parse_stars_payload

        payment = conn.execute("SELECT payload FROM payments WHERE id=? AND user_id=?",
                               (fact["id"], user_id)).fetchone()
        if not payment:
            return False, None
        try:
            order = parse_stars_payload(payment[0])
        except ValueError:
            return False, None
        if (order.buyer_user_id != user_id or order.amount_xtr != fact["amount"]
                or order.is_gift != gift):
            return False, None
        if order.telegram_payer_external_id is not None:
            # Canonical linked accounting is not consent for campaign attribution.
            return False, None
        proof = _stars_invoice_attribution(conn, user_id=user_id, invoice_reference=order.invoice_reference)
        reservations = conn.execute(
            "SELECT created_at FROM events WHERE user_id=? AND name='stars_invoice_measurement' "
            "AND source='telegram' AND correlation_id=? LIMIT 2", (user_id, _stars_invoice_key(order.invoice_reference)),
        ).fetchall()
        issued = canonical_evidence_time(reservations[0][0]) if len(reservations) == 1 else None
    completed = canonical_evidence_time(fact["side_effects_done_at_utc"])
    if issued is not None and completed is not None and issued > completed:
        return False, None  # impossible receipt chronology cannot claim a purchase
    valid = (proof.get("measurement_receipt") == projection["measurement_receipt"]
             and normalize_attribution(proof) == parse_event_meta(projection["attribution_json"]))
    when = completed if valid and issued is not None else None
    if when is not None and money is not None:
        money.append(VerifiedReceiptMoney(fact["currency"], fact["amount"], _net_capture(fact, as_of), when))
    return valid, when


def record_payment_conversion_dry_run_safe(
    *,
    source_platform: str,
    source_event: str,
    external_event_id: str,
    user_id: int,
    amount_minor: int,
    currency: str,
    gift: bool = False,
    attribution: dict[str, Any] | None = None,
    payload: dict[str, Any] | None = None,
    stars_invoice_reference: str = "",
) -> ConversionEnqueueResult:
    """Best-effort payment ingestion that can never fail the payment path."""

    try:
        with db() as conn:
            ensure_schema(conn)
            # Provider metadata is not proof of a visitor's consent. Keep
            # historical labels only for invoices lacking a canonical quote.
            local = dict(attribution or {})
            local.pop("measurement_scope", None)
            local.pop("measurement_receipt", None)
            if source_platform == "yookassa":
                proof = _quote_attribution(conn, payment_id=external_event_id, user_id=user_id)
                if proof is not None:
                    local = proof
            elif source_platform == "telegram_stars":
                local = _stars_invoice_attribution(conn, user_id=user_id, invoice_reference=stars_invoice_reference)
            item = build_dry_run_conversion(
                conversion_type=payment_conversion_type(gift=gift),
                source_platform=source_platform,
                source_event=source_event,
                external_event_id=external_event_id,
                user_id=user_id,
                amount_minor=amount_minor,
                currency=currency,
                attribution=local,
                payload=payload,
                target_provider="none",
            )
            return _insert_dry_run_item(conn, item, stars_invoice_reference=stars_invoice_reference,
                                        payment_owner=True)
    except sqlite3.Error as exc:
        return _failed_enqueue_result(
            exc,
            source_platform=source_platform,
            source_event=source_event,
            external_event_id=external_event_id,
        )
    except OSError as exc:
        return _failed_enqueue_result(
            exc,
            source_platform=source_platform,
            source_event=source_event,
            external_event_id=external_event_id,
        )
    except RuntimeError as exc:
        return _failed_enqueue_result(
            exc,
            source_platform=source_platform,
            source_event=source_event,
            external_event_id=external_event_id,
        )
    except (TypeError, ValueError) as exc:
        return _failed_enqueue_result(
            exc,
            source_platform=source_platform,
            source_event=source_event,
            external_event_id=external_event_id,
        )


def conversion_hub_snapshot(period: str = "today") -> dict[str, Any]:
    """Return only aggregates: prepared rows and canonical payment proof separately."""
    from services.growth_unit_economics import read_fulfilled_counts_in_conn

    normalized_period = normalize_period(period)
    start = _period_start(normalized_period)
    with db() as conn:
        ensure_schema(conn)
        where = "WHERE mode='dry_run' AND status='planned' AND dispatch_allowed=0"
        params: list[Any] = []
        if start:
            # Legacy SQLite/PostgreSQL defaults used a space separator.
            # Normalize both forms so today's purchases are never excluded.
            where += " AND REPLACE(SUBSTR(COALESCE(created_at, ''),1,19),' ','T') >= ?"
            params.append(start[:19])
        count_rows = conn.execute(
            f"""
            SELECT conversion_type, source_platform, COUNT(*) AS n,
                   SUM(CASE WHEN measurement_scope='first_party_link_v2' THEN 1 ELSE 0 END) AS consent_n
            FROM growth_conversion_outbox
            {where}
            GROUP BY conversion_type, source_platform
            """.strip(),
            tuple(params),
        ).fetchall()
        canonical = read_fulfilled_counts_in_conn(conn, start=start)

    counts: dict[str, int] = {}
    payment_counts: dict[str, dict[str, int]] = {}
    consent_counts: dict[str, int] = {}
    messenger_counts: dict[str, dict[str, int]] = {}
    for row in count_rows:
        kind = str(row["conversion_type"] if hasattr(row, "keys") else row[0])
        platform = str(row["source_platform"] if hasattr(row, "keys") else row[1])
        count = int((row["n"] if hasattr(row, "keys") else row[2]) or 0)
        counts[kind] = counts.get(kind, 0) + count
        if kind in {"payment_success", "gift_paid"}:
            payment_counts.setdefault(platform, {})[kind] = count
        consent_counts[kind] = consent_counts.get(kind, 0) + int((row["consent_n"] if hasattr(row, "keys") else row[3]) or 0)
        if kind in {"demo_ack", "tariff_open", "bot_start", "payment_started"}:
            messenger = platform if platform in {"telegram", "vk", "max"} else "unknown"
            bucket = messenger_counts.setdefault(messenger, {})
            bucket[kind] = bucket.get(kind, 0) + count
    from services.growth_goal_mapping import external_delivery_policy

    external_delivery = {}
    for provider in ("yandex_metrika", "yandex_direct", "vk_ads"):
        blocked_reasons: dict[str, int] = {}
        for kind, count in counts.items():
            status, reason = external_delivery_policy(kind, provider)
            if status == "blocked":
                blocked_reasons[reason] = blocked_reasons.get(reason, 0) + count
        external_delivery[provider] = {
            "status": "blocked", "eligible": 0, "submitted": 0, "confirmed": 0,
            "blocked_local_previews": sum(blocked_reasons.values()),
            "blocked_reasons": blocked_reasons,
        }
    return {
        "ok": True,
        "period": normalized_period,
        "mode": "dry_run",
        "dispatch_allowed": False,
        "total": sum(counts.values()),
        # These fields describe queued local preparations, not canonical money.
        "counts": counts,
        "payment_counts_by_provider": payment_counts,
        "canonical_fulfilled": canonical,
        "consent_counts": consent_counts,
        "messenger_counts": messenger_counts,
        "external_delivery": external_delivery,
    }


def _external_purchase_evidence(conn: Any, row: dict[str, Any], *, as_of: datetime) -> tuple[str, str, str, str]:
    """Use existing exact registered receipt and fulfilled-payment owners; no exported identifiers."""
    from services.admin_ad_links import ad_link_sources
    from services.growth_conversion_event_bridge import verified_registered_entry
    from services.growth_click_tracking import external_conversion_preference_in_conn
    from services.growth_unit_economics import VerifiedReceiptMoney

    receipt, uid = row.get("measurement_receipt"), row.get("user_id")
    if (row.get("mode") != "dry_run" or row.get("status") != "planned" or row.get("dispatch_allowed") != 0
            or row.get("target_provider") != "none" or type(uid) is not int or uid <= 0):
        return "unverified", "unknown", "unknown", "unknown"
    if not receipt:
        return "unbound", "unknown", "unknown", "unknown"
    if (row.get("measurement_scope") != "first_party_link_v2" or not isinstance(receipt, str)
            or not re.fullmatch(r"growth-measurement:[a-f0-9]{64}", receipt)):
        return "unverified", "unknown", "unknown", "unknown"
    starts = conn.execute("SELECT id,user_id,source,meta,correlation_id,created_at FROM events WHERE user_id=? "
                          "AND correlation_id=? AND name='funnel_start_command' LIMIT 2", (uid, receipt)).fetchall()
    if len(starts) != 1:
        return "unverified", "unknown", "unknown", "unknown"
    entry = dict(starts[0])
    platform = entry["source"]
    proof = verified_registered_entry(conn, entry)
    if not proof:
        return "unverified", "unknown", "unknown", "unknown"
    if _measurement_declined_since(conn, user_id=uid, platform=platform, after_event_id=entry["id"]):
        return "local_withdrawn", "unknown", "unknown", "unknown"
    # The canonical buyer/payment proof, fulfillment, refund reconciliation and
    # actual completion timestamp all come from the existing money projection.
    money: list[VerifiedReceiptMoney] = []
    valid, completed = verified_payment_projection(conn, row, as_of=as_of, money=money)
    if not valid or completed is None or len(money) != 1:
        return "unverified_purchase", "unknown", "unknown", "unknown"
    if money[0].net_minor is None:
        return "refund_review", "unknown", "unknown", "unknown"
    if money[0].net_minor != money[0].gross_minor:
        return "reversed_or_partial", "unknown", "unknown", "unknown"
    lane = "direct" if proof.get("entry_kind") == "direct_bot" else "chooser"
    # The registered source label is confirmed by the same link/receipt
    # proof above. It is not evidence that an external ad click occurred.
    source = proof.get("source")
    if not isinstance(source, str) or source not in ad_link_sources():
        source = "unknown"
    return "verified_local_only", f"{lane}:{platform}", external_conversion_preference_in_conn(conn, uid), source


def external_conversion_readiness(period: str = "week") -> dict[str, Any]:
    """Read-only bounded audit of actual local purchase preparations, not an export queue."""
    from collections import Counter

    normalized = normalize_period(period)
    if period != normalized:
        raise ValueError("Некорректный период отчёта.")
    now = _utc_now()
    start = _period_start(normalized)
    # No identifiers are retained in the result. All provider deliveries remain
    # prohibited regardless of evidence, refusal, environment or connection flags.
    base: dict[str, Any] = {"complete": False, "period": normalized, "delivery": "blocked", "dispatch_allowed": False,
                            "eligible": 0, "submitted": 0, "confirmed": 0, "counts": {}, "lanes": {}, "preferences": {}, "sources": {}}
    with db() as conn:
        ensure_schema(conn)
        where = "WHERE conversion_type IN ('payment_success','gift_paid')"
        args: tuple[Any, ...] = ()
        if start is not None:
            where += " AND REPLACE(SUBSTR(COALESCE(created_at,''),1,19),' ','T')>=?"
            args = (start[:19],)
        rows = [dict(raw) for raw in conn.execute(
            f"SELECT conversion_type,source_platform,source_event,external_event_id,user_id,amount_minor,currency,"
            f"mode,status,dispatch_allowed,target_provider,measurement_scope,measurement_receipt,attribution_json "
            f"FROM growth_conversion_outbox {where} ORDER BY id DESC LIMIT 201", args).fetchall()]  # nosec B608 - fixed clauses
        if len(rows) > 200:
            return {**base, "reason": "scope_exceeds_200"}
        identities = Counter((row.get("source_platform"), row.get("external_event_id")) for row in rows)
        counts: Counter[str] = Counter()
        lanes: Counter[str] = Counter()
        preferences: Counter[str] = Counter()
        source_lanes: dict[str, Counter[str]] = {}
        source_preferences: dict[str, Counter[str]] = {}
        for row in rows:
            if identities[(row.get("source_platform"), row.get("external_event_id"))] != 1:
                counts["duplicate_identity"] += 1
                continue
            status, lane, preference, source = _external_purchase_evidence(conn, row, as_of=now)
            counts[status] += 1
            if status == "verified_local_only":
                lanes[lane] += 1
                preferences[preference] += 1
                source_lanes.setdefault(source, Counter())[lane] += 1
                source_preferences.setdefault(source, Counter())[preference] += 1
    sources = {source: {"lanes": dict(source_lanes[source]), "preferences": dict(source_preferences[source])}
               for source in sorted(source_lanes)}
    return {**base, "complete": True, "counts": dict(counts), "lanes": dict(lanes),
            "preferences": dict(preferences), "sources": sources}


def format_external_conversion_readiness(period: str) -> str:
    header = "Готовность внешних конверсий · только внутренняя диагностика"
    footer = ("Отправка заблокирована: нет отдельно разрешённого контракта, проверенной привязки покупателя к рекламному идентификатору и подтверждённой цели назначения. "
              "Яндекс Метрика / Директ / VK: отправка не разрешена. Локальное согласие не является согласием на внешнюю отправку. "
              "Статусы рекламных площадок для отдельных покупок не подтверждены. Идентификаторы и суммы не выводятся. Команда пользователя: /conversionprivacy, отдельный отказ /conversionoff.")
    try:
        snapshot = external_conversion_readiness(period)
    except (sqlite3.Error, OSError):
        return f"{header}\nДоказательства недоступны, не считать нулём.\n{footer}"
    except (ValueError, RuntimeError):
        return f"{header}\nДоказательства неполны, не считать нулём.\n{footer}"
    if not snapshot["complete"]:
        return f"{header}\nПериод превышает 200 подготовленных покупок; выберите более короткий период. Полнота не подтверждена.\n{footer}"
    from services.admin_ad_links import ad_link_sources

    counts, lanes, prefs = snapshot["counts"], snapshot["lanes"], snapshot["preferences"]
    known_sources = ad_link_sources()
    source_lines = ["Источники зарегистрированных ссылок: прямой вход / выбор сайта, только локальная атрибуция; не доказательство рекламного клика или расхода."]
    for source, item in snapshot["sources"].items():
        source_counts = item["lanes"]
        source_prefs = item["preferences"]
        channels = ", ".join(f"{label} {source_counts.get('direct:'+key,0)}/{source_counts.get('chooser:'+key,0)}"
                             for key, label in (("telegram","TG"),("vk","VK"),("max","MAX")))
        source_lines.append(f"— {known_sources[source]}: {channels}; отказ {source_prefs.get('refused',0)}, "
                            f"без разрешения {source_prefs.get('default_denied',0)}, "
                            f"отказ не подтверждён {source_prefs.get('unverified_denied',0)}.")
    if not snapshot["sources"]:
        source_lines.append("Нет подтверждённых локальных покупок с действующей привязкой.")
    lines = [header, f"Период подготовки (UTC): {period}; рассмотрено локальных строк: {sum(counts.values())}.",
        f"Подтверждённые покупки с действующей локальной привязкой без изменения суммы: {counts.get('verified_local_only',0)}.",
        f"Без привязки: {counts.get('unbound',0)}; отзыв локального учёта: {counts.get('local_withdrawn',0)}; неоднозначные доказательства: {counts.get('unverified',0)+counts.get('unverified_purchase',0)+counts.get('duplicate_identity',0)}.",
        f"Сверка возврата: {counts.get('refund_review',0)}; полный или частичный возврат: {counts.get('reversed_or_partial',0)}.",
        "Подтверждённые локальные покупки без изменения суммы, прямой вход / выбор сайта:",
        *[f"— {platform.upper()}: {lanes.get('direct:'+platform,0)} / {lanes.get('chooser:'+platform,0)}" for platform in ("telegram","vk","max")],
        f"Среди подтверждённых локальных строк: отдельный сохранённый отказ {prefs.get('refused',0)}; разрешение не предоставлено: {prefs.get('default_denied',0)}; состояние отказа не подтверждено: {prefs.get('unverified_denied',0)}.",
        *source_lines, footer]
    return "\n".join(lines)


def _degraded_report(period: str, exc: BaseException) -> str:
    log.warning("Conversion Hub report degraded: %s", type(exc).__name__)
    return "\n".join([
        "🧪 Conversion Hub",
        "",
        f"Период: {period}",
        "Статус: DEGRADED",
        f"Причина: {type(exc).__name__}:{exc}",
        "",
        "Safety lock:",
        "— основной платёжный и пользовательский контур продолжает работу;",
        "— postback sender отсутствует;",
        "— dispatch_allowed=False.",
    ])


def build_conversion_hub_report(period: str = "today") -> str:
    normalized_period = normalize_period(period)
    try:
        return format_conversion_hub_report(conversion_hub_snapshot(normalized_period))
    except sqlite3.Error as exc:
        return _degraded_report(normalized_period, exc)
    except OSError as exc:
        return _degraded_report(normalized_period, exc)
    except RuntimeError as exc:
        return _degraded_report(normalized_period, exc)
    except (TypeError, ValueError) as exc:
        return _degraded_report(normalized_period, exc)
