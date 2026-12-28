from __future__ import annotations

from dataclasses import dataclass
import os
import re
import sqlite3

from config.settings import settings
from core.time_utils import utc_now
from services.db import db


def _row_value(row, key: str, index: int, default=None):
    if row is None:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    if hasattr(row, "keys"):
        try:
            return row[key]
        except (KeyError, TypeError, IndexError):
            pass
    try:
        return row[index]
    except (TypeError, KeyError, IndexError):
        return default


@dataclass(frozen=True)
class ReferralActor:
    account_id: int
    platform: str
    external_user_id: str
    linked_at: str
    verified_at: str | None


def _ordinary_account_id(platform: str, external_user_id: str) -> int | None:
    from services.accounts.identity import _platform_scoped_account_id
    from services.messenger.platforms import parse_platform

    norm = parse_platform(platform)
    if norm is None or not external_user_id or len(external_user_id) > 128:
        return None
    if norm == "telegram":
        if not re.fullmatch(r"[1-9][0-9]{0,18}", external_user_id):
            return None
        value = int(external_user_id)
        return value if value < 2**63 else None
    return _platform_scoped_account_id(norm, external_user_id)


def _actor_in_conn(conn, platform: str, external_user_id: str) -> ReferralActor | None:
    ordinary = _ordinary_account_id(platform, external_user_id)
    if ordinary is None:
        return None
    row = conn.execute("""
        SELECT i.account_id,i.linked_at,i.verified_at
        FROM account_channel_identities i JOIN accounts a ON a.account_id=i.account_id
        WHERE i.platform=? AND i.external_user_id=? AND a.status='active'
        AND (i.account_id=? OR COALESCE(i.verified_at,'')<>'')
        """, (platform, external_user_id, ordinary)).fetchone()
    if row is None or not 0 < int(row["account_id"]) < 2**63:
        return None
    return ReferralActor(int(row["account_id"]), platform, external_user_id,
                         str(row["linked_at"]), str(row["verified_at"]) if row["verified_at"] else None)


def read_referral_actor(platform: str, external_user_id: str) -> ReferralActor | None:
    """Read the current canonical sender without creating or relinking a profile."""
    try:
        with db() as conn:
            return _actor_in_conn(conn, platform, external_user_id)
    except (sqlite3.Error, OSError, ValueError):
        return None


def referral_payload_for_actor(actor: ReferralActor) -> str | None:
    """Reader-first rollout: legacy issuance only if numeric ownership is unambiguous.

    V2 recognition is always enabled; issuing V2 is a separate, default-off
    deployment decision after the reader-compatible release is proven.
    """
    try:
        with db() as conn:
            if _actor_in_conn(conn, actor.platform, actor.external_user_id) != actor:
                return None
            if os.getenv("REFERRAL_CANONICAL_LINKS_ENABLED", "0").strip() == "1":
                return f"ref_v2_{actor.account_id}"
            if conn.execute("""
                SELECT 1 FROM account_channel_identities
                WHERE platform='telegram' AND external_user_id=? AND account_id<>?
                """, (str(actor.account_id), actor.account_id)).fetchone() is not None:
                return None
            return f"ref_{actor.account_id}"
    except (sqlite3.Error, OSError, ValueError):
        return None


def set_referral(referrer_id: int, referred_id: int, *, platform: str,
                 external_user_id: str, canonical_version: int = 1) -> bool:
    referrer = int(referrer_id)
    referred = int(referred_id)
    ordinary = _ordinary_account_id(platform, external_user_id)
    if (not 0 < referrer < 2**63 or not 0 < referred < 2**63
            or referrer == referred or ordinary is None or canonical_version not in (1, 2)):
        return False
    with db() as conn:
        # The canonical recipient, active referrer and legacy collision fence
        # are checked in the same statement as the first-write-wins insert.
        # Old referrals and rewards are never rewritten or retroactively moved.
        cursor = conn.execute(
            """
            INSERT INTO referrals(referred_id, referrer_id, joined_at, reward_given)
            SELECT ?,?,?,0
            WHERE EXISTS(SELECT 1 FROM accounts a JOIN account_channel_identities i ON i.account_id=a.account_id
                         WHERE a.account_id=? AND a.status='active')
              AND EXISTS(SELECT 1 FROM accounts a JOIN account_channel_identities i ON i.account_id=a.account_id
                         WHERE a.account_id=? AND a.status='active' AND i.platform=? AND i.external_user_id=?
                           AND (i.account_id=? OR COALESCE(i.verified_at,'')<>''))
              AND (?=2 OR NOT EXISTS(SELECT 1 FROM account_channel_identities i
                         WHERE i.platform='telegram' AND i.external_user_id=? AND i.account_id<>?))
            ON CONFLICT(referred_id) DO NOTHING
            """.strip(),
            (referred, referrer, utc_now().replace(microsecond=0).isoformat(),
             referrer, referred, platform, external_user_id, ordinary,
             canonical_version, str(referrer), referrer),
        )
        return int(getattr(cursor, "rowcount", 0) or 0) == 1


def get_referrer(referred_id: int) -> int | None:
    with db() as conn:
        row = conn.execute(
            "SELECT referrer_id FROM referrals WHERE referred_id=? LIMIT 1",
            (int(referred_id),),
        ).fetchone()
    raw = _row_value(row, "referrer_id", 0)
    return int(raw) if raw is not None else None


def reward_already_given(referred_id: int) -> bool:
    with db() as conn:
        row = conn.execute(
            "SELECT reward_given FROM referrals WHERE referred_id=? LIMIT 1",
            (int(referred_id),),
        ).fetchone()
    return bool(row and int(_row_value(row, "reward_given", 0, 0) or 0) == 1)


def referrer_bonus_count(referrer_id: int) -> int:
    """How many paid-referral rewards have been recorded for this referrer."""
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(1) AS n FROM referrals WHERE referrer_id=? AND COALESCE(reward_given,0)=1",
            (int(referrer_id),),
        ).fetchone()
    return int(_row_value(row, "n", 0, 0) or 0)


def can_reward_referrer(referrer_id: int) -> bool:
    limit = int(getattr(settings, "REF_MAX_BONUSES", 10) or 10)
    if limit <= 0:
        return True
    return referrer_bonus_count(int(referrer_id)) < limit


def mark_reward_given(referred_id: int, reward_days: int) -> bool:
    """Compatibility entrypoint backed by the canonical practice-token ledger.

    Legacy subscription payment code still calls this function. The reward itself
    is now an idempotent practice-token grant, so hard token enforcement and the
    user-visible balance agree with the referral message.
    """
    from services.reward_tokens import grant_referral_reward

    result = grant_referral_reward(
        referred_user_id=int(referred_id),
        reward_tokens=int(reward_days),
        provider="legacy_subscription",
        provider_payment_id=f"legacy-referral:{int(referred_id)}",
        source="legacy_paid_referral",
    )
    return bool(result and result.inserted)
