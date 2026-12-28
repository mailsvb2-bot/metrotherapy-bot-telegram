from __future__ import annotations

import os
from dataclasses import dataclass
from secrets import token_hex
from typing import Any, Callable, Sequence

from services.accounts.identity import ensure_account, lock_verified_account_identity
from services.db import db, tx
from services.engine_state import mark_payment_runtime_floor_in_conn
from services.messenger.platforms import MessengerPlatform, normalize_platform, parse_platform
from services.messenger.preferences import get_channel_snapshot
from services.practice_token_contract import package_by_id

_REQUIRED_SCHEMA_TABLES = frozenset({
    "premium_entitlements",
    "premium_delivery_outbox",
    "consultation_requests",
})

VIDEO_ENTITLEMENT = "stress_video_course"
CONSULTATION_ENTITLEMENT = "consultation_60m"
VIDEO_PACKAGES = frozenset({"practice_antistress_60", "practice_personal_month"})
CONSULTATION_PACKAGES = frozenset({"practice_personal_month"})


@dataclass(frozen=True)
class PremiumGrantResult:
    video_granted: bool = False
    consultation_granted: bool = False
    outbox_created: int = 0
    consultation_request_created: bool = False


def ensure_schema(conn: Any) -> None:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'",
    ).fetchall()
    existing = {str(row["name"] if hasattr(row, "keys") else row[0]) for row in rows}
    missing = sorted(_REQUIRED_SCHEMA_TABLES - existing)
    if missing:
        raise RuntimeError(f"premium_entitlements_schema_not_migrated:{','.join(missing)}")


def package_entitlement_types(package_id: str) -> tuple[str, ...]:
    package_id = (package_id or "").strip()
    out: list[str] = []
    if package_id in VIDEO_PACKAGES:
        out.append(VIDEO_ENTITLEMENT)
    if package_id in CONSULTATION_PACKAGES:
        out.append(CONSULTATION_ENTITLEMENT)
    return tuple(out)


def _canonical_premium_user_id(user_id: int, *, platform: str | None = None) -> int:
    """Resolve either a canonical id or an exact platform-scoped identity.

    A bare external number is never searched across all messengers. Callers that
    still receive a transport id must supply its platform, which makes the
    lookup unambiguous.
    """

    uid = int(user_id)
    norm = normalize_platform(platform) if platform else None
    with db() as conn:
        if norm:
            row = conn.execute(
                """
                SELECT account_id FROM account_channel_identities
                WHERE platform=? AND external_user_id=? LIMIT 1
                """.strip(),
                (norm, str(uid)),
            ).fetchone()
            if row is not None:
                return int(row["account_id"])
        row = conn.execute(
            "SELECT account_id FROM accounts WHERE account_id=? LIMIT 1",
            (uid,),
        ).fetchone()
        if row is not None:
            return int(row["account_id"])
    return ensure_account(uid)


def video_course_url() -> str:
    return (
        os.getenv("STRESS_VIDEO_COURSE_URL")
        or os.getenv("VIDEO_COURSE_URL")
        or "https://metrotherapy.ru/antistress-course"
    ).strip()


def consultation_admin_note(*, user_id: int, platform: str, external_user_id: str | None, package_title: str, provider_payment_id: str) -> str:
    return (
        "New consultation request\n\n"
        f"Package: {package_title}\n"
        f"user_id: {int(user_id)}\n"
        f"platform: {platform}\n"
        f"external_user_id: {external_user_id or '-'}\n"
        f"provider_payment_id: {provider_payment_id or '-'}\n\n"
        "Admin must contact the user and schedule a 60-minute consultation."
    )


def video_course_message(*, package_title: str) -> str:
    return (
        "Video course access is open\n\n"
        f"Package: {package_title}.\n\n"
        "Video course URL:\n"
        f"{video_course_url()}\n\n"
        "Use this at a comfortable pace. This is not medical care or psychotherapy."
    )


def consultation_user_message(*, package_title: str) -> str:
    return (
        "Consultation request created\n\n"
        f"Package: {package_title}.\n"
        "The package includes one 60-minute consultation request.\n\n"
        "An administrator will contact you in this messenger."
    )


def delivery_targets(user_id: int, *, fallback_platform: str = MessengerPlatform.TELEGRAM.value) -> list[tuple[str, str | None]]:
    uid = _canonical_premium_user_id(int(user_id))
    targets: list[tuple[str, str | None]] = []

    with db() as conn:
        rows = conn.execute(
            """
            SELECT platform, external_user_id
            FROM account_channel_identities
            WHERE account_id=?
            ORDER BY platform
            """.strip(),
            (uid,),
        ).fetchall()

    for identity in rows:
        platform = normalize_platform(str(identity["platform"] or fallback_platform))
        external_user_id = (identity["external_user_id"] or "").strip() or None
        if platform == MessengerPlatform.TELEGRAM.value and not external_user_id:
            external_user_id = str(uid)
        item = (platform, external_user_id)
        if item not in targets:
            targets.append(item)

    if targets:
        return targets

    snapshot = get_channel_snapshot(uid)
    for identity in snapshot.get("identities", []):
        platform = normalize_platform(str(identity.get("platform") or fallback_platform))
        external_user_id = (identity.get("external_user_id") or "").strip() or None
        if platform == MessengerPlatform.TELEGRAM.value and not external_user_id:
            external_user_id = str(uid)
        item = (platform, external_user_id)
        if item not in targets:
            targets.append(item)

    if not targets:
        targets.append((normalize_platform(fallback_platform), str(uid)))
    return targets



def _strict_delivery_targets_in_conn(conn: Any, user_id: int) -> list[tuple[str, str]]:
    """Current verified canonical routes only; never raw-number fallback."""
    result = []
    rows = conn.execute(
        "SELECT platform,external_user_id FROM account_channel_identities "
        "WHERE account_id=? AND verified_at IS NOT NULL AND verified_at<>'' ORDER BY platform,external_user_id",
        (user_id,),
    ).fetchall()
    for row in rows:
        platform = parse_platform(str(row["platform"] or ""))
        external = str(row["external_user_id"] or "").strip()
        if platform and external and lock_verified_account_identity(
            conn, account_id=user_id, platform=platform, external_user_id=external,
        ):
            target = (platform, external)
            if target not in result:
                result.append(target)
    return result


def _require_exact_premium_grant_owner(
    conn: Any, *, user_id: int, package_id: str, provider: str, provider_payment_id: str,
) -> None:
    row = conn.execute(
        "SELECT user_id,package_id,tokens_granted FROM payment_token_grants WHERE provider=? AND provider_payment_id=?",
        (provider, provider_payment_id),
    ).fetchone()
    if (row is None or int(row["user_id"]) != user_id or row["package_id"] != package_id
            or int(row["tokens_granted"]) != package_by_id(package_id).tokens):
        raise RuntimeError("premium_exact_grant_owner_conflict")


def _insert_entitlement(
    conn: Any,
    *,
    user_id: int,
    package_id: str,
    entitlement_type: str,
    provider: str,
    provider_payment_id: str,
    source: str,
) -> bool:
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO premium_entitlements(
            user_id, package_id, entitlement_type, provider, provider_payment_id, source, status, idempotency_key
        ) VALUES(?,?,?,?,?,?,?,?)
        """.strip(),
        (
            int(user_id), package_id, entitlement_type, provider, provider_payment_id,
            source, "active", f"premium:{provider}:{provider_payment_id}:{entitlement_type}",
        ),
    )
    return int(getattr(cursor, "rowcount", 0) or 0) > 0


def _insert_outbox(
    conn: Any,
    *,
    user_id: int,
    platform: str,
    external_user_id: str | None,
    delivery_kind: str,
    title: str,
    body: str,
    idempotency_key: str,
    provider: str,
    provider_payment_id: str,
    canonical_route_required: bool = False,
) -> bool:
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO premium_delivery_outbox(
            user_id, platform, external_user_id, delivery_kind, title, body, status, idempotency_key,
            provider, provider_payment_id, canonical_route_required
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        """.strip(),
        (int(user_id), normalize_platform(platform), external_user_id, delivery_kind, title, body, "pending", idempotency_key,
         provider, provider_payment_id, int(canonical_route_required)),
    )
    return int(getattr(cursor, "rowcount", 0) or 0) > 0


def _insert_consultation_request(
    conn: Any,
    *,
    user_id: int,
    platform: str,
    external_user_id: str | None,
    package_id: str,
    provider: str,
    provider_payment_id: str,
    note: str,
) -> bool:
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO consultation_requests(
            user_id, platform, external_user_id, package_id, provider, provider_payment_id,
            status, contact_payload, admin_note, idempotency_key
        ) VALUES(?,?,?,?,?,?,?,?,?,?)
        """.strip(),
        (
            int(user_id), normalize_platform(platform), external_user_id, package_id, provider,
            provider_payment_id, "new", note, note, f"consultation:{provider}:{provider_payment_id}",
        ),
    )
    return int(getattr(cursor, "rowcount", 0) or 0) > 0


def grant_premium_entitlements_for_payment(
    *,
    user_id: int,
    package_id: str,
    provider: str,
    provider_payment_id: str,
    source: str = "webhook",
    fallback_platform: str = MessengerPlatform.TELEGRAM.value,
    payment_guard: Callable[[Any], None] | None = None,
    canonical_owner: bool = False,
    canonical_route_required: bool = False,
) -> PremiumGrantResult:
    if canonical_route_required and not canonical_owner:
        raise ValueError("premium_canonical_route_requires_exact_owner")
    uid = int(user_id) if canonical_owner else _canonical_premium_user_id(int(user_id), platform=fallback_platform)
    package = package_by_id(package_id)
    entitlement_types = package_entitlement_types(package.package_id)
    if not entitlement_types:
        return PremiumGrantResult()

    targets: Sequence[tuple[str, str | None]] = () if canonical_route_required else delivery_targets(uid, fallback_platform=fallback_platform)
    video_granted = False
    consultation_granted = False
    outbox_created = 0
    consultation_request_created = False

    with db() as conn:
        with tx(conn):
            if payment_guard is not None:
                payment_guard(conn)
            ensure_schema(conn)
            if canonical_owner:
                _require_exact_premium_grant_owner(
                    conn, user_id=uid, package_id=package.package_id, provider=provider, provider_payment_id=provider_payment_id,
                )
            if canonical_route_required:
                targets = _strict_delivery_targets_in_conn(conn, uid)
                if not targets:
                    raise RuntimeError("premium_canonical_delivery_route_missing")
            if VIDEO_ENTITLEMENT in entitlement_types:
                video_granted = _insert_entitlement(
                    conn,
                    user_id=uid,
                    package_id=package.package_id,
                    entitlement_type=VIDEO_ENTITLEMENT,
                    provider=provider,
                    provider_payment_id=provider_payment_id,
                    source=source,
                )
                for platform, external_user_id in targets:
                    if _insert_outbox(
                        conn,
                        user_id=uid,
                        platform=platform,
                        external_user_id=external_user_id,
                        delivery_kind="video_course_access",
                        title="Video course access",
                        body=video_course_message(package_title=package.title),
                        idempotency_key=f"premium_delivery:{provider}:{provider_payment_id}:video:{platform}:{external_user_id or ''}",
                        provider=provider, provider_payment_id=provider_payment_id,
                        canonical_route_required=canonical_route_required,
                    ):
                        outbox_created += 1

            if CONSULTATION_ENTITLEMENT in entitlement_types:
                consultation_granted = _insert_entitlement(
                    conn,
                    user_id=uid,
                    package_id=package.package_id,
                    entitlement_type=CONSULTATION_ENTITLEMENT,
                    provider=provider,
                    provider_payment_id=provider_payment_id,
                    source=source,
                )
                primary_platform, primary_external_user_id = targets[0]
                if _insert_outbox(
                    conn,
                    user_id=uid,
                    platform=primary_platform,
                    external_user_id=primary_external_user_id,
                    delivery_kind="consultation_user_notice",
                    title="Consultation request",
                    body=consultation_user_message(package_title=package.title),
                    idempotency_key=(
                        f"premium_delivery:{provider}:{provider_payment_id}:"
                        f"consultation_user:{primary_platform}:{primary_external_user_id or ''}"
                    ),
                    provider=provider, provider_payment_id=provider_payment_id,
                    canonical_route_required=canonical_route_required,
                ):
                    outbox_created += 1
                note = consultation_admin_note(
                    user_id=uid,
                    platform=primary_platform,
                    external_user_id=primary_external_user_id,
                    package_title=package.title,
                    provider_payment_id=provider_payment_id,
                )
                consultation_request_created = _insert_consultation_request(
                    conn,
                    user_id=uid,
                    platform=primary_platform,
                    external_user_id=primary_external_user_id,
                    package_id=package.package_id,
                    provider=provider,
                    provider_payment_id=provider_payment_id,
                    note=note,
                )

    return PremiumGrantResult(
        video_granted=video_granted,
        consultation_granted=consultation_granted,
        outbox_created=outbox_created,
        consultation_request_created=consultation_request_created,
    )


def pending_delivery(limit: int = 20, *, user_id: int | None = None) -> list[dict[str, Any]]:
    with db() as conn:
        ensure_schema(conn)
        if user_id is None:
            rows = conn.execute(
                """
                SELECT id, user_id, platform, external_user_id, delivery_kind, title, body, attempts, last_error
                FROM premium_delivery_outbox
                WHERE status='pending'
                ORDER BY id ASC
                LIMIT ?
                """.strip(),
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, platform, external_user_id, delivery_kind, title, body, attempts, last_error
                FROM premium_delivery_outbox
                WHERE status='pending' AND user_id=?
                ORDER BY id ASC
                LIMIT ?
                """.strip(),
                (int(user_id), int(limit)),
            ).fetchall()
    return [dict(row) for row in rows]


def _outbox_entitlement_in_conn(conn: Any, row: Any) -> tuple[str, str] | None:
    kinds = {
        "video_course_access": (VIDEO_ENTITLEMENT, "video"),
        "consultation_user_notice": (CONSULTATION_ENTITLEMENT, "consultation_user"),
    }
    kind = kinds.get(str(row["delivery_kind"]))
    if kind is None:
        return None
    entitlement, key_kind = kind
    targets = conn.execute(
        "SELECT provider,provider_payment_id FROM premium_entitlements "
        "WHERE user_id=? AND entitlement_type=? AND status='active'",
        (row["user_id"], entitlement),
    ).fetchall()
    matches = [
        (str(target["provider"]), str(target["provider_payment_id"]))
        for target in targets
        if row["idempotency_key"] == (
            f"premium_delivery:{target['provider']}:{target['provider_payment_id']}:"
            f"{key_kind}:{row['platform']}:{row['external_user_id'] or ''}"
        )
    ]
    if len(matches) != 1:
        return None
    provider, payment = matches[0]
    # Old rows have both fields NULL. Their exact generated key and canonical
    # active entitlement, not a split/substring guess, establish the owner.
    stored = (row["provider"], row["provider_payment_id"])
    if stored not in ((None, None), (provider, payment)):
        return None
    return provider, payment


def _lock_premium_payment_owner(conn: Any, *, provider: str, payment: str, user_id: int) -> bool:
    if provider == "telegram_stars":
        # Import locally; Stars fulfillment itself uses this premium owner.
        from services.payments.telegram_stars import lock_stars_payment_transition

        exists = conn.execute("SELECT 1 FROM payments WHERE telegram_charge_id=?", (payment,)).fetchone()
        if exists is None:
            return False
        refund, _ = lock_stars_payment_transition(conn, payment)
        if refund:
            return False
        row = conn.execute(
            "SELECT user_id,provider_status,processing_status FROM payments WHERE telegram_charge_id=?", (payment,),
        ).fetchone()
        return bool(row and row["user_id"] == user_id and row["provider_status"] == "succeeded"
                    and row["processing_status"] == "side_effects_done")
    if provider == "yookassa":
        from services.payments.reconciliation import YooKassaPaymentScopeConflict, read_yookassa_payment_row_in_conn

        try:
            row = read_yookassa_payment_row_in_conn(conn, payment, lock=True)
        except YooKassaPaymentScopeConflict:
            return False
        # The payment can retain a legacy transport id; the exact canonical
        # grant proves which user owns the premium entitlement.
        grant = conn.execute(
            "SELECT user_id FROM payment_token_grants WHERE provider='yookassa' AND provider_payment_id=?",
            (payment,),
        ).fetchone()
        return bool(row and grant and grant["user_id"] == user_id and row["provider_status"] == "succeeded"
                    and row["processing_status"] == "side_effects_done")
    if provider == "gift_claim":
        # A claimed gift is ineligible for buyer refund. Do not send while
        # activation is merely claiming, or to a different recipient.
        claimed = conn.execute(
            "UPDATE gift_claims SET status=status WHERE gift_token=? AND status='claimed' AND recipient_user_id=?",
            (payment, user_id),
        )
        return int(claimed.rowcount) == 1
    return False


def claim_premium_delivery(delivery_id: int) -> dict[str, Any] | None:
    """Claim a current pending row before any external I/O.

    Ownership locks precede the outbox CAS, the same order used for refunds.
    An old pending snapshot cannot send after refund_pending/cancelled; an
    in-flight send prevents a refund from asserting no delivery. A crash or
    ambiguous ACK leaves sending/unknown for recovery, never a retry.
    """
    token = token_hex(16)
    with db() as conn:
        with tx(conn):
            row = conn.execute("SELECT * FROM premium_delivery_outbox WHERE id=? AND status='pending'", (delivery_id,)).fetchone()
            if row is None:
                return None
            owner = _outbox_entitlement_in_conn(conn, row)
            if owner is None:
                return None
            provider, payment = owner
            user_id = int(row["user_id"])
            if not _lock_premium_payment_owner(conn, provider=provider, payment=payment, user_id=user_id):
                return None
            current = conn.execute(
                "SELECT * FROM premium_delivery_outbox WHERE id=? AND status='pending'", (delivery_id,),
            ).fetchone()
            if current is None or current["user_id"] != user_id or _outbox_entitlement_in_conn(conn, current) != owner:
                return None
            if current["canonical_route_required"] and not lock_verified_account_identity(
                conn, account_id=user_id, platform=str(current["platform"]),
                external_user_id=str(current["external_user_id"] or ""),
            ):
                return None
            updated = conn.execute(
                "UPDATE premium_delivery_outbox SET status='sending',claim_token=?,attempts=attempts+1,"
                "provider=?,provider_payment_id=?,last_error='',updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='pending' AND claim_token IS NULL",
                (token, provider, payment, delivery_id),
            )
            if int(updated.rowcount) != 1:
                return None
            result = dict(current)
            mark_payment_runtime_floor_in_conn(conn)
            result.update(claim_token=token, provider=provider, provider_payment_id=payment)
            return result



def premium_delivery_claim_current(delivery_id: int, claim_token: str) -> bool:
    """Revalidate the same claimed owner immediately before provider egress."""
    with db() as conn:
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM premium_delivery_outbox WHERE id=? AND status='sending' AND claim_token=?",
                (delivery_id, claim_token),
            ).fetchone()
            if row is None:
                return False
            owner = _outbox_entitlement_in_conn(conn, row)
            if owner is None:
                return False
            if not _lock_premium_payment_owner(conn, provider=owner[0], payment=owner[1], user_id=int(row["user_id"])):
                return False
            current = conn.execute(
                "SELECT * FROM premium_delivery_outbox WHERE id=? AND status='sending' AND claim_token=?",
                (delivery_id, claim_token),
            ).fetchone()
            if current is None or current["user_id"] != row["user_id"] or _outbox_entitlement_in_conn(conn, current) != owner:
                return False
            return not current["canonical_route_required"] or lock_verified_account_identity(
                conn, account_id=int(current["user_id"]), platform=str(current["platform"]),
                external_user_id=str(current["external_user_id"] or ""),
            )


def mark_delivery_sent(delivery_id: int, *, claim_token: str, receipt_digest: str) -> bool:
    if len(receipt_digest) != 64 or any(c not in "0123456789abcdef" for c in receipt_digest):
        raise ValueError("premium_receipt_digest_invalid")
    with db() as conn:
        with tx(conn):
            updated = conn.execute(
                "UPDATE premium_delivery_outbox SET status='sent',receipt_digest=?,last_error='',updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='sending' AND claim_token=?",
                (receipt_digest, int(delivery_id), claim_token),
            )
            return int(updated.rowcount) == 1


def mark_delivery_failed(delivery_id: int, error: str, *, claim_token: str, external_attempted: bool) -> bool:
    # Only a failure proven to occur before any call can be released to pending.
    # An exception/timeout/reply ambiguity after the call is not a negative ACK.
    status = "delivery_unknown" if external_attempted else "pending"
    with db() as conn:
        with tx(conn):
            updated = conn.execute(
                "UPDATE premium_delivery_outbox SET status=?,claim_token=?,last_error=?,updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='sending' AND claim_token=?",
                (status, claim_token if external_attempted else None, str(error)[:500], int(delivery_id), claim_token),
            )
            return int(updated.rowcount) == 1


def consultation_requests_summary(limit: int = 20, *, user_id: int | None = None) -> list[dict[str, Any]]:
    with db() as conn:
        ensure_schema(conn)
        if user_id is None:
            rows = conn.execute(
                """
                SELECT id, user_id, platform, external_user_id, package_id, provider_payment_id,
                       status, contact_payload, admin_note, created_at
                FROM consultation_requests
                ORDER BY id DESC
                LIMIT ?
                """.strip(),
                (int(limit),),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, user_id, platform, external_user_id, package_id, provider_payment_id,
                       status, contact_payload, admin_note, created_at
                FROM consultation_requests
                WHERE user_id=?
                ORDER BY id DESC
                LIMIT ?
                """.strip(),
                (int(user_id), int(limit)),
            ).fetchall()
    return [dict(row) for row in rows]
