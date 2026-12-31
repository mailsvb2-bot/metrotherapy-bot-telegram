from __future__ import annotations

import logging
import sqlite3

from services.db import db
from services.practice_token_contract import normalize_delivery_mode
from services.practice_tokens import enforcement_mode, token_economy_enabled
from services.probe_ledger import is_synthetic_user_id
from services.subscription import has_access

log = logging.getLogger(__name__)


def _source_rows(conn, query: str, user_id: int | None, *, joined: bool = False):
    # The optional exact point predicate shares the bulk source's criteria;
    # most scheduler candidates continue to use a single unfiltered bulk query.
    if user_id is None:
        return conn.execute(query).fetchall()
    suffix = " AND u.user_id=?" if joined else " AND user_id=?"
    return conn.execute(query + suffix, (int(user_id),)).fetchall()


def subscription_user_ids(slot: str, *, user_id: int | None = None) -> list[int]:
    if slot not in {"morning", "evening"}:
        return []
    try:
        with db() as conn:
            if slot == "morning":
                query = """
                    SELECT user_id FROM subscriptions
                    WHERE COALESCE(status,'active')='active'
                      AND COALESCE(total_morning,0) > 0
                      AND COALESCE(used_morning,0) < COALESCE(total_morning,0)
                    """.strip()
            else:
                query = """
                    SELECT user_id FROM subscriptions
                    WHERE COALESCE(status,'active')='active'
                      AND COALESCE(total_evening,0) > 0
                      AND COALESCE(used_evening,0) < COALESCE(total_evening,0)
                    """.strip()
            rows = _source_rows(conn, query, user_id)
        return [int(row[0]) for row in rows]
    except sqlite3.Error:
        log.exception("subscription entitlement query failed")
        return []


def practice_wallet_user_ids(*, user_id: int | None = None) -> list[int]:
    if not token_economy_enabled() or enforcement_mode() == "off":
        return []
    try:
        with db() as conn:
            rows = _source_rows(conn, """
                SELECT user_id FROM practice_wallets
                WHERE COALESCE(available_tokens,0) > 0
                """.strip(), user_id)
        return [int(row[0]) for row in rows]
    except sqlite3.Error:
        log.exception("practice token entitlement query failed")
        return []


def has_current_auto_entitlement(user_id: int, slot: str) -> bool:
    """Strict point recheck of the same paid source chosen by bulk discovery."""
    uid = int(user_id)
    if slot not in {"morning", "evening"} or is_synthetic_user_id(uid):
        return False
    if token_economy_enabled() and enforcement_mode() != "off":
        return (uid in practice_wallet_user_ids(user_id=uid)
                and uid in token_scheduled_user_ids(slot, user_id=uid))
    return (uid in subscription_user_ids(slot, user_id=uid)
            and uid in configured_user_ids(slot, user_id=uid))


def configured_user_ids(slot: str, *, user_id: int | None = None) -> list[int]:
    """Users who explicitly configured the requested automatic-delivery slot.

    A global MORNING_TIME/EVENING_TIME default is an operator fallback, not user
    consent. Automatic PRE prompts therefore require a non-empty per-user slot
    time. Legacy subscription entitlement remains slot-specific on its own.
    """

    if slot not in {"morning", "evening"}:
        return []
    try:
        with db() as conn:
            if slot == "morning":
                query = """
                    SELECT user_id
                    FROM users
                    WHERE NULLIF(TRIM(COALESCE(work_time,'')), '') IS NOT NULL
                    """.strip()
            else:
                query = """
                    SELECT user_id
                    FROM users
                    WHERE NULLIF(TRIM(COALESCE(home_time,'')), '') IS NOT NULL
                    """.strip()
            rows = _source_rows(conn, query, user_id)
        return [int(row[0]) for row in rows]
    except sqlite3.Error:
        log.exception("explicit auto-audio schedule query failed")
        return []


def token_scheduled_user_ids(slot: str, *, user_id: int | None = None) -> list[int]:
    """Users whose explicit time and token delivery mode allow this slot.

    single_daily is deterministic: an explicitly configured morning slot wins;
    if morning is not configured, an explicit evening slot is used. paused never
    schedules automatic delivery.
    """

    if slot not in {"morning", "evening"}:
        return []
    try:
        with db() as conn:
            if slot == "morning":
                query = """
                    SELECT u.user_id
                    FROM users AS u
                    LEFT JOIN user_practice_preferences AS p ON p.user_id=u.user_id
                    WHERE NULLIF(TRIM(COALESCE(u.work_time,'')), '') IS NOT NULL
                      AND COALESCE(NULLIF(TRIM(p.delivery_mode),''),'single_daily')
                          IN ('single_daily','morning_only','both')
                    """.strip()
            else:
                query = """
                    SELECT u.user_id
                    FROM users AS u
                    LEFT JOIN user_practice_preferences AS p ON p.user_id=u.user_id
                    WHERE NULLIF(TRIM(COALESCE(u.home_time,'')), '') IS NOT NULL
                      AND (
                            COALESCE(NULLIF(TRIM(p.delivery_mode),''),'single_daily')
                                IN ('evening_only','both')
                         OR (
                            COALESCE(NULLIF(TRIM(p.delivery_mode),''),'single_daily')='single_daily'
                            AND NULLIF(TRIM(COALESCE(u.work_time,'')), '') IS NULL
                         )
                      )
                    """.strip()
            rows = _source_rows(conn, query, user_id, joined=True)
        return [int(row[0]) for row in rows]
    except sqlite3.Error:
        log.exception("token auto-audio schedule query failed")
        return []


def _slot_time_from_row(row, normalized_slot: str, *, token_mode: bool) -> str | None:
    if row is None:
        return None

    work_time = str(row["work_time"] or "").strip()
    home_time = str(row["home_time"] or "").strip()
    requested = work_time if normalized_slot == "morning" else home_time
    if not requested:
        return None

    if not token_mode:
        return requested

    mode = normalize_delivery_mode(str(row["delivery_mode"] or "single_daily"))
    if mode == "paused":
        return None
    if mode == "morning_only":
        return requested if normalized_slot == "morning" else None
    if mode == "evening_only":
        return requested if normalized_slot == "evening" else None
    if mode == "both":
        return requested
    if normalized_slot == "morning":
        return requested
    return requested if not work_time else None



def slot_times_for_users(user_ids: list[int], slot: str) -> dict[int, str]:
    """Bulk reads for discovery only; point authorization remains at delivery."""
    normalized_slot = "morning" if str(slot) == "morning" else "evening"
    token_mode = token_economy_enabled() and enforcement_mode() != "off"
    ids = list(dict.fromkeys(int(uid) for uid in user_ids))
    result: dict[int, str] = {}
    try:
        with db() as conn:
            for i in range(0, len(ids), 400):
                batch = ids[i:i+400]
                marks = ",".join("?" for _ in batch)
                rows = conn.execute(
                    "SELECT u.user_id,u.work_time,u.home_time,p.delivery_mode "
                    "FROM users AS u LEFT JOIN user_practice_preferences AS p ON p.user_id=u.user_id "
                    f"WHERE u.user_id IN ({marks})", tuple(batch),
                ).fetchall()
                for row in rows:
                    hm = _slot_time_from_row(row, normalized_slot, token_mode=token_mode)
                    if hm:
                        result[int(row["user_id"])] = hm
    except sqlite3.Error:
        log.exception("auto-audio bulk slot schedule lookup failed")
        return {}
    return result

def slot_time_for_user(user_id: int, slot: str) -> str | None:
    """Return an explicitly consented automatic-delivery time, never a global default."""

    normalized_slot = "morning" if str(slot) == "morning" else "evening"
    try:
        with db() as conn:
            row = conn.execute(
                """
                SELECT u.work_time, u.home_time, p.delivery_mode
                FROM users AS u
                LEFT JOIN user_practice_preferences AS p ON p.user_id=u.user_id
                WHERE u.user_id=?
                """,
                (int(user_id),),
            ).fetchone()
    except sqlite3.Error:
        log.exception("auto-audio slot schedule lookup failed")
        return None
    return _slot_time_from_row(row, normalized_slot, token_mode=token_economy_enabled() and enforcement_mode() != "off")



def eligible_user_ids(slot: str) -> list[int]:
    """Bulk source of truth for automatic PRE prompts.

    Automatic delivery requires both paid entitlement and an explicit user
    schedule. Token-based access additionally respects the configured cadence.
    Synthetic probe identities intentionally receive real test entitlements during
    production verification and must never become runtime delivery candidates.
    """

    if slot not in {"morning", "evening"}:
        return []

    if token_economy_enabled() and enforcement_mode() != "off":
        source = practice_wallet_user_ids()
        scheduled = set(token_scheduled_user_ids(slot))
    else:
        source = subscription_user_ids(slot)
        scheduled = set(configured_user_ids(slot))

    return sorted(
        {
            int(uid)
            for uid in source
            if int(uid) in scheduled and not is_synthetic_user_id(int(uid))
        }
    )


def has_entitlement(user_id: int, slot: str) -> bool:
    normalized_slot = "morning" if str(slot) == "morning" else "evening"
    try:
        return bool(has_access(int(user_id), normalized_slot))
    except sqlite3.Error:
        log.exception("paid entitlement check failed")
        return enforcement_mode() == "soft"
    except TypeError:
        log.exception("paid entitlement value check failed")
        return enforcement_mode() == "soft"
    except ValueError:
        log.exception("paid entitlement value check failed")
        return enforcement_mode() == "soft"
