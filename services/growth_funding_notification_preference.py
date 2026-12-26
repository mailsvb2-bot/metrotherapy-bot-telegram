"""Funding warning recipient consent only. Delivery is deliberately unavailable.

The existing messenger outbox owns inbound replies only (VK/MAX); provider
retry/recipient guarantees do not cover unsolicited admin notifications across
all three channels. Never enqueue into it from this preference owner.
"""
from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any

from services import growth_funding_requests as funding
from services import growth_funding_warnings as warnings
from services import growth_yandex_balance as balance
from services.db import db, tx
from services.migrations._helpers import table_exists

_PLATFORMS = {"telegram", "vk", "max"}
_EXTERNAL = re.compile(r"[1-9][0-9]{0,18}")
_SOURCE = re.compile(r"[A-Za-z0-9_.:@-]{1,180}")


def _recipient_binding(conn: Any, actor: int, platform: str, external: str | None = None) -> str | None:
    if platform not in _PLATFORMS:
        return None
    primary = conn.execute("""SELECT t.external_user_id,t.linked_at FROM account_channel_identities t
        JOIN accounts a ON a.account_id=t.account_id
        WHERE t.account_id=? AND t.platform='telegram' AND t.external_user_id=? AND a.status='active'""",
        (actor, str(actor))).fetchone()
    if primary is None:
        return None
    identity = conn.execute("""SELECT external_user_id,linked_at,verified_at
        FROM account_channel_identities WHERE account_id=? AND platform=?""", (actor, platform)).fetchone()
    if identity is None or not _EXTERNAL.fullmatch(str(identity["external_user_id"])):
        return None
    selected = identity["external_user_id"]
    # Enrollment supplies the authenticated private event's sender. Readback
    # resolves only the canonical identity row and never accepts a chat ID
    # from command text.
    if external is not None and external != selected:
        return None
    if platform == "telegram":
        if selected != str(actor):
            return None
        return warnings._digest([actor, platform, selected, primary["linked_at"]])
    if not identity["verified_at"]:
        return None
    # verified_at can be preserved by existing identity updates. Require
    # exact retained consumed bridge proof for the current external recipient,
    # originating from the canonical Telegram owner. Never copy bridge tokens.
    bridge = conn.execute("""SELECT used_at FROM user_channel_bridge_tokens
        WHERE purpose='switch_messenger' AND account_id=? AND consumed_account_id=? AND created_from_platform='telegram'
          AND created_from_external_user_id=? AND target_platform=? AND used_platform=?
          AND used_external_user_id=? AND used_at IS NOT NULL AND used_at>=?
          AND expires_at IS NOT NULL AND created_at<=used_at AND used_at<=expires_at
        ORDER BY used_at DESC LIMIT 1""",
        (actor, actor, str(actor), platform, platform, selected, identity["linked_at"])).fetchone()
    if bridge is None:
        return None
    return warnings._digest([actor, platform, selected, primary["linked_at"], identity["linked_at"], bridge["used_at"]])


def _consent(conn: Any, account: Any) -> Any:
    if account is None or not table_exists(conn, "growth_funding_notification_preference"):
        return None
    return conn.execute("""SELECT * FROM growth_funding_notification_preference
        WHERE account_digest=? AND provider_account_id=? ORDER BY version DESC LIMIT 1""",
        warnings._key(account)).fetchone()


# These are source-contract blockers, not provider availability probes.
# The shared outbound helper may select another channel; the existing outbox
# is for VK/MAX inbound replies and reclaims abandoned attempts. A successful
# reply does not establish an independently authorized notification transport.
_TRANSPORT_BLOCKERS = {
    "telegram": ("NO_UNSOLICITED_OUTBOX", "ACCEPTANCE_RECONCILIATION_UNPROVEN"),
    "vk": ("INBOUND_REPLY_ONLY", "AMBIGUOUS_RETRY_UNSAFE", "ACCEPTANCE_RECONCILIATION_UNPROVEN"),
    "max": ("INBOUND_REPLY_ONLY", "AMBIGUOUS_RETRY_UNSAFE", "ACCEPTANCE_RECONCILIATION_UNPROVEN"),
}


def _episode_readiness(conn: Any, account: Any, actor: int, consent: Any, adapter: Any) -> str:
    """Current local eligibility only; never authorizes or attempts delivery."""
    if account is None or adapter is None:
        return "CABINET_UNVERIFIED"
    if consent is None or not consent["enabled"]:
        return "CONSENT_OFF"
    if int(consent["actor_id"]) != actor:
        return "OTHER_OWNER"
    if _recipient_binding(conn, actor, consent["platform"]) != consent["recipient_digest"]:
        return "RECIPIENT_UNVERIFIED"
    identity = balance.read_direct_account_identity(actor, adapter.account, conn=conn)
    if identity["state"] != "RECENT_ACCOUNT_IDENTITY" or identity["account_currency"] != "RUB":
        return "CABINET_UNVERIFIED"
    policy = warnings._policy(conn, account)
    if policy is None or policy["mode"] != "recommend":
        return "NO_RECOMMENDATION_POLICY"
    episode = warnings._open(conn, account, int(policy["version"]))
    if episode is None:
        return "NO_OPEN_WARNING"
    if int(episode["actor_id"]) != actor:
        return "OTHER_OWNER"
    if (episode["notification_state"] != "TRANSPORT_UNPROVEN"
            or episode["notification_version"] != consent["version"]):
        return "CONSENT_VERSION_CHANGED"
    # A recorded episode retains the original observation; a newer snapshot
    # is not proof that the old warning's recommendation still applies.
    if episode["observation_digest"] != identity["observation_digest"]:
        return "WARNING_EVIDENCE_CHANGED"
    now = balance._now()
    try:
        observed = datetime.fromisoformat(episode["observed_at"])
        as_of = datetime.fromisoformat(episode["as_of"])
    except (TypeError, ValueError):
        return "WARNING_EVIDENCE_UNVERIFIED"
    if not (funding._utc(observed) and funding._utc(as_of)
            and observed <= as_of <= now <= observed + timedelta(seconds=120)
            and observed.astimezone(balance.ZoneInfo("Europe/Moscow")).date() ==
                now.astimezone(balance.ZoneInfo("Europe/Moscow")).date()):
        return "WARNING_EVIDENCE_STALE"
    return "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED"


def _status(conn: Any, account: Any, actor: int, adapter: Any = None) -> dict[str, Any]:
    consent = _consent(conn, account)
    own = consent is not None and int(consent["actor_id"]) == actor
    enabled = bool(consent is not None and consent["enabled"])
    verified = bool(own and enabled and _recipient_binding(conn, actor, consent["platform"]) == consent["recipient_digest"])
    other = enabled and not own
    episode_state = _episode_readiness(conn, account, actor, consent, adapter)
    dispatch_state = None
    if own and account is not None:
        policy = warnings._policy(conn, account)
        episode = warnings._open(conn, account, int(policy["version"])) if policy is not None else None
        if episode is not None and int(episode["actor_id"]) == actor:
            dispatch_state = episode["dispatch_state"]
    from services.messenger.funding_warning_delivery import enabled as delivery_enabled
    return {"available": account is not None and not other and table_exists(conn, "growth_funding_notification_preference"),
            "account_tag": warnings._tag(account) if account is not None and not other else None,
            "version": int(consent["version"]) if consent is not None and not other else 0,
            "opt_in": verified, "consent_saved": own and enabled, "recipient_verified": verified, "platform": consent["platform"] if verified else None,
            "state": "OTHER_OWNER" if other else "TRANSPORT_UNPROVEN" if verified else "RECIPIENT_UNVERIFIED" if own and enabled else "OFF",
            "episode_state": episode_state,
            "transport_blockers": list(_TRANSPORT_BLOCKERS[consent["platform"]]) if verified and not delivery_enabled() else [],
            "delivery_feature_enabled": delivery_enabled(), "dispatch_state": dispatch_state,
            "delivery_supported": False, "delivery_queued": dispatch_state == "QUEUED", "delivered": False}


def read_notification_preference(actor_id: int) -> dict[str, Any]:
    adapter = warnings._current_adapter(actor_id)
    try:
        with db() as conn:
            result = _status(conn, warnings._account(conn, adapter), actor_id, adapter)
        if adapter is not None:
            balance._reauthorize(actor_id, adapter)
        funding._actor(actor_id)
        return result
    except (PermissionError, sqlite3.Error, OSError):
        funding._actor(actor_id)
        return {"available": False, "account_tag": None, "version": 0, "opt_in": False,
                "consent_saved": False, "recipient_verified": False, "platform": None, "state": "UNAVAILABLE",
                "episode_state": "UNAVAILABLE", "transport_blockers": [],
                "delivery_feature_enabled": False, "dispatch_state": None,
                "delivery_supported": False, "delivery_queued": False, "delivered": False}


def change_notification_preference(actor_id: int, *, enabled: bool, expected_version: int,
                                   account_tag: str, platform: str, private_recipient: str,
                                   source_id: str) -> dict[str, Any]:
    """Accept only the existing private command adapter's actual sender."""
    if (type(enabled) is not bool or type(expected_version) is not int or expected_version < 0
            or not isinstance(account_tag, str) or not re.fullmatch(r"[a-f0-9]{24}", account_tag)
            or platform not in _PLATFORMS or not isinstance(private_recipient, str)
            or not _EXTERNAL.fullmatch(private_recipient) or not isinstance(source_id, str)
            or not _SOURCE.fullmatch(source_id)):
        raise ValueError("invalid private notification consent")
    adapter = warnings._current_adapter(actor_id)
    now = balance._now()
    with db() as conn, tx(conn):
        balance._observation_lock(conn, now)
        account = warnings._account(conn, adapter)
        if (account is None or warnings._tag(account) != account_tag
                or not table_exists(conn, "growth_funding_notification_preference")):
            raise ValueError("current cabinet not confirmed")
        consent = _consent(conn, account)
        version = int(consent["version"]) if consent is not None else 0
        if version != expected_version:
            raise ValueError("stale notification preference")
        if consent is not None and consent["enabled"] and int(consent["actor_id"]) != actor_id:
            raise PermissionError("recipient belongs to another owner")
        binding = _recipient_binding(conn, actor_id, platform, private_recipient)
        if binding is None:
            raise PermissionError("private recipient is not verified")
        funding._actor(actor_id)
        balance._reauthorize(actor_id, adapter)
        if consent is not None and bool(consent["enabled"]) == enabled and int(consent["actor_id"]) == actor_id and (
                not enabled or (consent["platform"] == platform and consent["recipient_digest"] == binding)):
            return _status(conn, account, actor_id, adapter)
        if not enabled and consent is None:
            return _status(conn, account, actor_id, adapter)
        if _recipient_binding(conn, actor_id, platform, private_recipient) != binding:
            raise PermissionError("private recipient changed")
        conn.execute("""INSERT INTO growth_funding_notification_preference(account_digest,provider_account_id,version,
            actor_id,enabled,platform,recipient_digest,source_digest,changed_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (*warnings._key(account), version+1, actor_id, int(enabled), platform if enabled else None,
             binding if enabled else None, warnings._digest([platform, source_id]), now.isoformat()))
    return read_notification_preference(actor_id)


def warning_notification_metadata(conn: Any, account: Any, actor_id: int) -> tuple[str, int | None]:
    """Called under the warning owner's existing serialization lock, before
    inserting a new episode; persists no additional queue or delivery attempt.
    """
    consent = _consent(conn, account)
    if consent is None or not consent["enabled"]:
        return "NOT_REQUESTED", None
    version = int(consent["version"])
    if (int(consent["actor_id"]) != actor_id or
            _recipient_binding(conn, actor_id, consent["platform"]) != consent["recipient_digest"]):
        return "RECIPIENT_UNVERIFIED", version
    funding._actor(actor_id)
    return "TRANSPORT_UNPROVEN", version
