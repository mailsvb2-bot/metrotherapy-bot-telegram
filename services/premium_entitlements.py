from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from services.accounts.identity import ensure_account
from services.db import db, tx
from services.messenger.platforms import MessengerPlatform, normalize_platform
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
) -> bool:
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO premium_delivery_outbox(
            user_id, platform, external_user_id, delivery_kind, title, body, status, idempotency_key
        ) VALUES(?,?,?,?,?,?,?,?)
        """.strip(),
        (int(user_id), normalize_platform(platform), external_user_id, delivery_kind, title, body, "pending", idempotency_key),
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
) -> PremiumGrantResult:
    uid = _canonical_premium_user_id(int(user_id), platform=fallback_platform)
    package = package_by_id(package_id)
    entitlement_types = package_entitlement_types(package.package_id)
    if not entitlement_types:
        return PremiumGrantResult()

    targets = delivery_targets(uid, fallback_platform=fallback_platform)
    video_granted = False
    consultation_granted = False
    outbox_created = 0
    consultation_request_created = False

    with db() as conn:
        with tx(conn):
            if payment_guard is not None:
                payment_guard(conn)
            ensure_schema(conn)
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


def mark_delivery_sent(delivery_id: int) -> None:
    with db() as conn:
        with tx(conn):
            ensure_schema(conn)
            conn.execute(
                "UPDATE premium_delivery_outbox SET status='sent', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (int(delivery_id),),
            )


def mark_delivery_failed(delivery_id: int, error: str) -> None:
    with db() as conn:
        with tx(conn):
            ensure_schema(conn)
            conn.execute(
                """
                UPDATE premium_delivery_outbox
                SET attempts=attempts+1, last_error=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """.strip(),
                (str(error)[:500], int(delivery_id)),
            )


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
