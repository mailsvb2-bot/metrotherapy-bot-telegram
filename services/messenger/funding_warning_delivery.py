"""Typed one-shot funding warning extension for the existing delivery pool.

No independent worker, queue or retry path. The default is disabled.
Provider acceptance is not evidence that the owner read the message.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
from typing import Any

from core.candidate_access import exclusive_candidate_enabled, require_candidate_actor, require_candidate_lease
from core.time_utils import utc_now_iso
from services.db import db, tx

ORIGIN = "funding_warning"
TEXT = ("Есть подтверждённое локальное предупреждение по рекламному балансу. "
        "Откройте /adfunding forecast для свежей сверки. Это не счёт и не пополнение.")
_EVENT = re.compile(r"funding-warning:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_BUDGET_EVENT = re.compile(r"budget-warning:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")


def enabled() -> bool:
    return not exclusive_candidate_enabled() and os.getenv("GROWTH_FUNDING_WARNING_DELIVERY_ENABLED", "").strip() == "1"


def transport_enabled() -> bool:
    from services.growth_budget_notifications import delivery_enabled
    return enabled() or delivery_enabled()


def _event_id(key: str) -> str | None:
    match = _EVENT.fullmatch(key) or _BUDGET_EVENT.fullmatch(key)
    return match.group(1) if match else None


def _table(key: str) -> str:
    return "growth_budget_warning_evidence" if _BUDGET_EVENT.fullmatch(key) else "growth_funding_warning_evidence"


def _event_recipient(conn: Any, actor: int, key: str) -> tuple[str, str] | None:
    warning_id = _event_id(key)
    if warning_id is None:
        return None
    if _BUDGET_EVENT.fullmatch(key):
        from services.growth_budget_notifications import warning_recipient
        return warning_recipient(conn, actor, warning_id)
    return _recipient(conn, actor, warning_id)


def _recipient(conn: Any, actor: int, warning_id: str) -> tuple[str, str] | None:
    from services import growth_funding_notification_preference as preference
    from services import growth_funding_requests as funding
    from services import growth_funding_warnings as warnings
    from services import growth_yandex_balance as balance

    if not enabled():
        return None
    adapter = warnings._current_adapter(actor)
    account = warnings._account(conn, adapter)
    consent = preference._consent(conn, account)
    if preference._episode_readiness(conn, account, actor, consent, adapter) != "LOCAL_EVIDENCE_READY_TRANSPORT_BLOCKED":
        return None
    policy = warnings._policy(conn, account)
    episode = warnings._open(conn, account, int(policy["version"]))
    if episode is None or episode["warning_id"] != warning_id:
        return None
    identity = conn.execute("""SELECT external_user_id FROM account_channel_identities
        WHERE account_id=? AND platform=?""", (actor, consent["platform"])).fetchone()
    if identity is None:
        return None
    external = str(identity["external_user_id"])
    if preference._recipient_binding(conn, actor, consent["platform"], external) != consent["recipient_digest"]:
        return None
    funding._actor(actor)
    balance._reauthorize(actor, adapter)
    return consent["platform"], external


def enqueue_locked(conn: Any, actor: int, warning_id: str) -> bool:
    """Called only inside the warning owner's creation transaction/lock."""
    return _enqueue_locked(conn, actor, "funding-warning:"+warning_id)


def enqueue_budget_locked(conn: Any, actor: int, warning_id: str) -> bool:
    return _enqueue_locked(conn, actor, "budget-warning:"+warning_id)


def _enqueue_locked(conn: Any, actor: int, event_key: str) -> bool:
    warning_id = _event_id(event_key)
    if warning_id is None:
        return False
    current = _event_recipient(conn, actor, event_key)
    if current is None:
        return False
    platform, external = current
    now = utc_now_iso()
    table = _table(event_key)
    # Permanent episode marker survives outbox retention; replay cannot enqueue.
    reserved = conn.execute(f"""UPDATE {table} SET dispatch_state='QUEUED'
        WHERE warning_id=? AND actor_id=? AND dispatch_state='NOT_ENQUEUED'""", (warning_id, actor))  # nosec B608 - fixed owner tables
    if reserved.rowcount != 1:
        return False
    conn.execute("""INSERT INTO messenger_delivery_outbox(platform,external_user_id,canonical_user_id,event_key,action,
        replies_json,origin,status,attempts,available_at,created_at,updated_at)
        VALUES(?,?,?,?,?,'[]','funding_warning','pending',0,?,?,?)""",
        (platform, external, actor, event_key, ORIGIN, now, now, now))
    return True


def _preflight(item: Any) -> str:
    from services import growth_yandex_balance as balance

    warning_id = _event_id(item.event_key)
    if item.origin != ORIGIN or item.attempts != 1 or warning_id is None:
        return "REPLAY"
    try:
        with db() as conn, tx(conn):
            balance._observation_lock(conn, balance._now())
            owned = conn.execute("""SELECT status,attempts,origin,platform,external_user_id,
                canonical_user_id,event_key FROM messenger_delivery_outbox WHERE id=? AND lock_token=?""",
                (item.id, item.lock_token)).fetchone()
            if (owned is None or owned["status"] != "sending" or owned["attempts"] != 1
                    or owned["origin"] != ORIGIN or owned["platform"] != item.platform
                    or owned["external_user_id"] != item.external_user_id or owned["canonical_user_id"] != item.canonical_user_id
                    or owned["event_key"] != item.event_key):
                return "REPLAY"
            table = _table(item.event_key)
            episode = conn.execute(f"SELECT dispatch_state FROM {table} WHERE warning_id=?",  # nosec B608 - fixed owner tables
                                   (warning_id,)).fetchone()
            if episode is None or episode["dispatch_state"] != "QUEUED":
                return "REPLAY"
            if _event_recipient(conn, item.canonical_user_id, item.event_key) != (item.platform, item.external_user_id):
                return "BLOCKED"
            reserved = conn.execute(f"""UPDATE {table} SET dispatch_state='ATTEMPTING'
                WHERE warning_id=? AND dispatch_state='QUEUED' AND actor_id=?""", (warning_id, item.canonical_user_id))  # nosec B608 - fixed owner tables
            if reserved.rowcount != 1:
                return "REPLAY"
            # The canonical db() context owns the commit and propagates a
            # failure before this result can authorize provider I/O.
            return "AUTHORIZED"
    except (PermissionError, ValueError):
        return "BLOCKED"


class WarningEgressBlocked(RuntimeError):
    """The exact active consent could not be revalidated before provider I/O."""


def _check_egress(item: Any) -> None:
    from services import growth_yandex_balance as balance

    try:
        if not transport_enabled():
            raise WarningEgressBlocked("funding_warning_disabled")
        with db() as conn, tx(conn):
            balance._observation_lock(conn, balance._now())
            warning_id = _event_id(item.event_key)
            table = _table(item.event_key)
            row = conn.execute(f"""SELECT dispatch_state FROM {table}
                WHERE warning_id=? AND actor_id=?""", (warning_id, item.canonical_user_id)).fetchone()  # nosec B608 - fixed owner tables
            lease = conn.execute("""SELECT 1 FROM messenger_delivery_outbox WHERE id=? AND lock_token=? AND status='sending'
                AND origin='funding_warning' AND event_key=? AND attempts=1 AND platform=? AND external_user_id=? AND canonical_user_id=?""",
                (item.id, item.lock_token, item.event_key, item.platform, item.external_user_id, item.canonical_user_id)).fetchone()
            if (row is None or row["dispatch_state"] != "ATTEMPTING" or lease is None or
                    _event_recipient(conn, item.canonical_user_id, item.event_key) != (item.platform, item.external_user_id)):
                raise WarningEgressBlocked("funding_warning_identity_changed")
            conn.commit()
        require_candidate_lease()
        require_candidate_actor(item.platform, item.external_user_id)
    except (PermissionError, ValueError):
        raise WarningEgressBlocked("funding_warning_identity_changed") from None


def finish(item: Any, state: str, receipt_digest: str | None = None) -> bool:
    """Terminal only: no transition back to pending or retry."""
    if (state not in {"ACCEPTED", "UNKNOWN", "BLOCKED"} or (state == "ACCEPTED") != (receipt_digest is not None)
            or (receipt_digest is not None and not re.fullmatch(r"[a-f0-9]{64}", receipt_digest))):
        raise ValueError("invalid warning terminal state")
    warning_id = _event_id(item.event_key)
    if warning_id is None or item.origin != ORIGIN or (state == "ACCEPTED" and item.attempts != 1):
        raise ValueError("invalid warning claim")
    now = utc_now_iso()
    with db() as conn, tx(conn):
        updated = conn.execute("""UPDATE messenger_delivery_outbox
            SET status=?,sent_at=?,updated_at=?,locked_at=NULL,lock_token=NULL,last_error=?
            WHERE id=? AND lock_token=? AND status='sending' AND origin='funding_warning' AND event_key=?
                AND platform=? AND external_user_id=? AND canonical_user_id=?""",
            ("sent" if state == "ACCEPTED" else "dead", now if state == "ACCEPTED" else None,
             now, "" if state == "ACCEPTED" else "funding_warning_"+state.lower(),
             item.id, item.lock_token, item.event_key, item.platform, item.external_user_id, item.canonical_user_id))
        if updated.rowcount != 1:
            return False
        table = _table(item.event_key)
        changed = conn.execute(
            f"UPDATE {table} "  # nosec B608
            """SET dispatch_state=?,dispatch_receipt_digest=?
            WHERE warning_id=? AND actor_id=? AND
                ((?='ACCEPTED' AND dispatch_state='ATTEMPTING') OR (?!='ACCEPTED' AND dispatch_state IN ('QUEUED','ATTEMPTING')))""",
            (state, receipt_digest, warning_id, item.canonical_user_id, state, state))
        if changed.rowcount != 1:
            raise RuntimeError("warning outcome owner missing")
    return True


def receipt_digest(platform: str, external: str, result: Any) -> str | None:
    """Accept only a concrete provider message reference and matching recipient where supplied."""
    reference = None
    if platform == "vk" and type(result) is int and result > 0:
        reference = str(result)  # response to the exact user_id request
    elif platform == "max" and isinstance(result, dict):
        recipient, body = result.get("recipient"), result.get("body")
        if (isinstance(recipient, dict) and recipient.get("chat_type") == "dialog"
                and str(recipient.get("user_id")) == external and isinstance(body, dict)
                and isinstance(body.get("mid"), str) and 0 < len(body["mid"].strip()) <= 256):
            reference = body["mid"]
    elif platform == "telegram":
        chat = getattr(result, "chat", None)
        message = getattr(result, "message_id", None)
        if chat is not None and getattr(chat, "type", "") == "private" and str(getattr(chat, "id", "")) == external and type(message) is int and message > 0:
            reference = str(message)
    return hashlib.sha256(f"{platform}:{external}:{reference}".encode()).hexdigest() if reference is not None else None


async def deliver(item: Any, sender: Any) -> bool:
    from runtime.messenger_senders import provider_delivery_scope
    from services.messenger.provider_transport import single_attempt_scope

    if item.attempts != 1:
        await asyncio.to_thread(finish, item, "UNKNOWN")
        return False
    # Revalidate immediately before any provider effect; no generic delivery
    # preference or fallback. A crash at any later point is unrecoverable
    # without provider reconciliation, so the next claim only marks UNKNOWN.
    admission = await asyncio.to_thread(_preflight, item)
    if admission == "REPLAY":
        return False
    if sender is None or admission != "AUTHORIZED":
        await asyncio.to_thread(finish, item, "BLOCKED")
        return False
    kwargs: dict[str, Any] = {"administrative_funding": True} if item.platform != "telegram" else {}
    if item.platform == "max":
        kwargs["attachments"] = []
    try:
        # Check once immediately before calling the sender, and once again
        # inside VK/MAX's transport worker just before its network operation.
        text = TEXT
        if _BUDGET_EVENT.fullmatch(item.event_key):
            from services.growth_budget_notifications import warning_text
            warning_id = _event_id(item.event_key)
            if warning_id is None:
                raise WarningEgressBlocked("budget_warning_unverified")
            text = await asyncio.to_thread(warning_text, warning_id)
        await asyncio.to_thread(_check_egress, item)
        with single_attempt_scope(before_egress=lambda: _check_egress(item)), provider_delivery_scope(item.event_key):
            result = await sender.send_text(item.external_user_id, text, **kwargs)
    except WarningEgressBlocked:
        await asyncio.to_thread(finish, item, "BLOCKED")
        return False
    digest = receipt_digest(item.platform, item.external_user_id, result)
    return bool(await asyncio.to_thread(finish, item, "ACCEPTED" if digest else "UNKNOWN", digest) and digest)
