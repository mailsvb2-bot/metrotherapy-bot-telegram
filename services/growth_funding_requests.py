"""Canonical advertising top-up request lifecycle; manual official handoff only.

No money is moved or stored, no invoice is invented, and no budget changed.
Provider evidence is independently read by the trusted adapter, never accepted
from a callback button, balance increase, screenshot or user-entered reference.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from services.db import db, tx

_PROVIDERS = {"yandex_direct": "direct.yandex.ru", "vk_ads": "ads.vk.com"}
_ID = re.compile(r"[A-Za-z0-9._:@-]{1,128}")
_HEX = re.compile(r"[a-f0-9]{64}")
_CURRENCY = re.compile(r"[A-Z]{3}")
_UNRESOLVED = frozenset({"manual_provider_payment_required", "awaiting_payment", "verification_pending", "reconciliation_required",
                         "invoice_created", "payment_link_created"})
_MAX_CONFIRMATION_AGE = timedelta(minutes=15)
_MAX_REQUEST_AGE = timedelta(hours=24)


class FundingRequestBlocked(RuntimeError):
    """No provider funding operation is authorized."""


@dataclass(frozen=True)
class FundingProviderEvidence:
    provider: str
    account_id: str
    request_id: str
    amount_minor: int
    currency: str
    transaction_id: str
    status: str
    credited_at: datetime
    observed_at: datetime
    evidence_digest: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utc(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() == timedelta(0)


def _actor(actor_id: int) -> None:
    from services.admin import is_platform_admin
    from services.growth_apply_gateway import require_campaign_operator

    if type(actor_id) is not int or not 0 < actor_id < 2**63 or not is_platform_admin(actor_id):
        raise PermissionError("Нет права управлять пополнением рекламного кабинета.")
    require_campaign_operator(actor_id, "budget_change")


def _manual_url(provider: str, url: Any) -> str:
    if not isinstance(url, str):
        raise FundingRequestBlocked("Официальный способ оплаты кабинета не подтверждён.")
    try:
        parts = urlsplit(url)
        # Exact HTTPS cabinet only; no query, fragment, credentials, redirect
        # selectors or generated payment link.
        if (parts.scheme != "https" or parts.netloc != _PROVIDERS[provider]
                or parts.path not in ("", "/") or parts.query or parts.fragment):
            raise FundingRequestBlocked("Официальный адрес кабинета не подтверждён.")
    except (ValueError, KeyError) as exc:
        raise FundingRequestBlocked("Официальный адрес кабинета не подтверждён.") from exc
    return f"https://{_PROVIDERS[provider]}/"


def read_funding_account(provider: str, account_id: str) -> Any:
    from services.growth_funding_account import read_funding_account as read
    return read(provider, account_id)


def _capability(provider: str, account_id: str, amount: int, currency: str, now: datetime) -> tuple[str, str, bool]:
    try:
        c = read_funding_account(provider, account_id)
    except (OSError, ValueError) as exc:
        raise FundingRequestBlocked("Возможности кабинета сейчас не подтверждены.") from exc
    if (getattr(c, "provider", None) != provider or getattr(c, "account_id", None) != account_id
            or getattr(c, "account_identity_verified", None) is not True or getattr(c, "verified", None) is not True
            or not _utc(getattr(c, "verified_at", None)) or not now - _MAX_CONFIRMATION_AGE <= c.verified_at <= now
            or not isinstance(c.supported_currencies, tuple) or currency not in c.supported_currencies
            or any(not isinstance(item, str) or not _CURRENCY.fullmatch(item) for item in c.supported_currencies)
            or type(c.minimum_amount_minor) is not int or type(c.maximum_amount_minor) is not int
            or not 0 < c.minimum_amount_minor <= amount <= c.maximum_amount_minor < 2**63):
        raise FundingRequestBlocked("Сумма, валюта или возможности этого кабинета не подтверждены.")
    url = _manual_url(provider, c.manual_provider_url)
    # Digest semantic facts, not the freshness timestamp (which is rechecked).
    transactions = c.transactions_read_supported is True
    payload = (provider, account_id, sorted(c.supported_currencies), c.minimum_amount_minor,
               c.maximum_amount_minor, url, transactions)
    return _digest(json.dumps(payload, ensure_ascii=True, separators=(",", ":"))), url, transactions


def _lock(conn: Any, now: datetime) -> None:
    # Same engine-state transactional lock pattern as the existing Growth
    # budget owner, but an independent request namespace; no budget mutation.
    conn.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 ("growth_funding_request_lock_v1", "locked", int(now.timestamp())))


def _snapshot(conn: Any, request_id: str, actor_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM growth_funding_requests WHERE request_id=? AND requested_by=?",
                       (request_id, actor_id)).fetchone()
    if row is None:
        raise FundingRequestBlocked("Запрос пополнения не найден.")
    return dict(row)


def _display_status(row: dict[str, Any]) -> str:
    if row.get("request_kind") == "planning_only" and row["status"] == "created":
        return "planning_handoff_local_only" if row["confirmed_at"] else "planning_local_only"
    return row["status"]


def _public(row: dict[str, Any], *, token: str | None = None, fresh_handoff: bool = False) -> dict[str, Any]:
    # Only the confirmed handoff reveals the official URL. No credentials,
    # bearer tokens, raw external transaction identifiers or confirmation hash.
    out = {k: row[k] for k in ("request_id", "provider", "amount_minor", "currency", "requested_by",
                               "created_at", "expires_at", "confirmation_expires_at", "status", "version", "confirmed_at", "credited_at")}
    out["account_id"] = row["advertising_account_id"]
    out["request_kind"] = row.get("request_kind", "provider_validated")
    out["status"] = _display_status(row)
    if out["request_kind"] == "planning_only":
        from services.growth_funding_account import official_cabinet_url
        out["official_cabinet_url"] = official_cabinet_url(row["provider"]) if fresh_handoff and out["status"] == "planning_handoff_local_only" else None
    out["manual_provider_url"] = row["manual_provider_url"] if fresh_handoff and row["status"] in {
        "manual_provider_payment_required", "awaiting_payment"} else None
    if token is not None:
        out["confirmation_token"] = token
    return out


def _history(conn: Any, row: dict[str, Any], now: datetime, reason: str) -> None:
    conn.execute("INSERT INTO growth_funding_request_history(request_id,version,status,actor_id,observed_at,reason) "
                 "VALUES(?,?,?,?,?,?)", (row["request_id"], row["version"], _display_status(row),
                                         row["requested_by"], now.isoformat(), reason))


def _transition(conn: Any, row: dict[str, Any], status: str, now: datetime, reason: str, *,
                token_digest: str | None = None, url: str | None = None,
                evidence: FundingProviderEvidence | None = None) -> dict[str, Any]:
    confirmed = row["confirmed_at"] or (now.isoformat() if status == "manual_provider_payment_required" else None)
    if conn.execute("""UPDATE growth_funding_requests SET status=?,confirmation_digest=?,confirmation_expires_at=?,manual_provider_url=?,
            confirmed_at=?,version=version+1,external_transaction_digest=?,evidence_digest=?,credited_at=?
            WHERE request_id=? AND requested_by=? AND version=?""",
        (status, token_digest, (now + _MAX_CONFIRMATION_AGE).isoformat() if token_digest else None, url, confirmed, _digest(evidence.transaction_id) if evidence else None,
         evidence.evidence_digest if evidence else None, evidence.credited_at.isoformat() if evidence else None,
         row["request_id"], row["requested_by"], row["version"])).rowcount != 1:
        raise FundingRequestBlocked("Запрос изменился; обновите сведения.")
    result = _snapshot(conn, row["request_id"], row["requested_by"])
    _history(conn, result, now, reason)
    return result


def _expiry(conn: Any, row: dict[str, Any], now: datetime) -> dict[str, Any]:
    if row["status"] in {"created", "validated"} and row["confirmation_expires_at"] is not None:
        if datetime.fromisoformat(row["confirmation_expires_at"]) <= now:
            return _transition(conn, row, "expired", now, "confirmation_expired")
    if datetime.fromisoformat(row["expires_at"]) > now:
        return row
    if row["status"] in {"created", "validated"}:
        return _transition(conn, row, "expired", now, "local_plan_expired" if row.get("request_kind") == "planning_only" else "confirmation_expired")
    if row["status"] in _UNRESOLVED - {"reconciliation_required"}:
        return _transition(conn, row, "reconciliation_required", now, "handoff_expired_payment_unknown")
    return row


def sweep_expired_funding_requests(*, limit: int = 100) -> dict[str, int]:
    """Advance only due local requests, even if the owner never reopens the bot.

    This is not a provider payment check. A handed-off request whose validity
    elapsed remains unresolved; it is never declared cancelled or credited.
    Reuse the same transactional lock, version and history as every owner read.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid funding expiry batch size")
    eligible = tuple(sorted(_UNRESOLVED - {"reconciliation_required"}))
    if len(eligible) != 5:
        raise ValueError("funding expiry status contract changed")
    totals = {"expired": 0, "reconciliation_required": 0}
    with db() as conn, tx(conn):
        now = _now()
        _lock(conn, now)
        # Refresh after acquisition so a waiting concurrent owner or scheduler
        # does not use a time from before it owned the transactional lock.
        now = _now()
        stamp = now.isoformat()
        rows = conn.execute("""SELECT * FROM growth_funding_requests
            WHERE (status IN ('created','validated') AND (expires_at<=? OR confirmation_expires_at<=?))
               OR (status IN (?,?,?,?,?) AND expires_at<=?)
            ORDER BY expires_at,request_id LIMIT ?""", (stamp, stamp, *eligible, stamp, limit)).fetchall()
        for raw in rows:
            row = dict(raw)
            result = _expiry(conn, row, now)
            if result["status"] != row["status"]:
                totals[result["status"]] += 1
    return totals


def prepare_funding_request(*, actor_id: int, provider: str, account_id: str, amount_minor: int,
                            currency: str, idempotency_key: str) -> dict[str, Any]:
    _actor(actor_id)
    if (not isinstance(provider, str) or provider not in _PROVIDERS or not isinstance(account_id, str) or not _ID.fullmatch(account_id)
            or type(amount_minor) is not int or not 0 < amount_minor < 2**63
            or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)
            or not isinstance(idempotency_key, str) or not _ID.fullmatch(idempotency_key)):
        raise FundingRequestBlocked("Некорректный запрос пополнения.")
    now = _now()
    capability, _, _ = _capability(provider, account_id, amount_minor, currency, now)
    _actor(actor_id)
    token = secrets.token_urlsafe(32)
    with db() as conn, tx(conn):
        _lock(conn, now)
        existing = conn.execute("SELECT * FROM growth_funding_requests WHERE requested_by=? AND idempotency_key=?",
                                (actor_id, idempotency_key)).fetchone()
        if existing is not None:
            row = _expiry(conn, dict(existing), now)
            if (row.get("request_kind") != "provider_validated" or
                    (row["provider"], row["advertising_account_id"], row["amount_minor"], row["currency"]) != (
                    provider, account_id, amount_minor, currency)):
                raise FundingRequestBlocked("Ключ уже привязан к другому запросу.")
            if row["status"] != "validated":
                return _public(row)
            if row["capability_digest"] != capability:
                raise FundingRequestBlocked("Возможности кабинета изменились; отмените старый запрос.")
            # Recover a lost preview after restart; rotates only the unconsumed
            # confirmation and never creates another request.
            return _public(_transition(conn, row, "validated", now, "confirmation_rotated",
                                       token_digest=_digest(token)), token=token)
        active = conn.execute("""SELECT * FROM growth_funding_requests WHERE provider=? AND advertising_account_id=?
            AND status NOT IN ('expired','cancelled','failed','credited') ORDER BY created_at""",
                              (provider, account_id)).fetchall()
        for prior in active:
            row = _expiry(conn, dict(prior), now)
            if row["status"] not in {"expired", "cancelled", "failed", "credited"}:
                raise FundingRequestBlocked("Есть незавершённый запрос этого кабинета. Сначала сверка.")
        request_id = str(uuid4())
        conn.execute("""INSERT INTO growth_funding_requests(request_id,provider,advertising_account_id,amount_minor,currency,
            requested_by,idempotency_key,created_at,expires_at,status,capability_digest,confirmation_digest,confirmation_expires_at,version)
            VALUES(?,?,?,?,?,?,?,?,?,'validated',?,?,?,1)""",
            (request_id, provider, account_id, amount_minor, currency, actor_id, idempotency_key,
             now.isoformat(), (now + _MAX_REQUEST_AGE).isoformat(), capability, _digest(token), (now + _MAX_CONFIRMATION_AGE).isoformat()))
        result = _snapshot(conn, request_id, actor_id)
        _history(conn, result, now, "validated_local_only")
        return _public(result, token=token)


def _planning_binding(actor_id: int, provider: str, account_id: str, currency: str, now: datetime, conn: Any = None) -> tuple[str, str]:
    from services.growth_funding_account import read_funding_account_identity
    identity = read_funding_account_identity(actor_id, provider, account_id, conn=conn, now=now)
    binding, observation = identity.get("identity_digest"), identity.get("observation_digest")
    if (identity.get("state") != "RECENT_ACCOUNT_IDENTITY" or identity.get("account_currency") != currency
            or not isinstance(binding, str) or not _HEX.fullmatch(binding)
            or not isinstance(observation, str) or not _HEX.fullmatch(observation)):
        raise FundingRequestBlocked("Сначала подтвердите свежий баланс и валюту именно этого кабинета.")
    return binding, observation


def prepare_funding_plan(*, actor_id: int, provider: str, account_id: str, amount_minor: int,
                         currency: str, idempotency_key: str) -> dict[str, Any]:
    """Record an owner-entered local planning amount, not a validated funding request."""
    _actor(actor_id)
    if (provider not in _PROVIDERS or not isinstance(account_id, str) or not _ID.fullmatch(account_id)
            or type(amount_minor) is not int or not 0 < amount_minor < 10**14
            or not isinstance(currency, str) or not _CURRENCY.fullmatch(currency)
            or not isinstance(idempotency_key, str) or not _ID.fullmatch(idempotency_key)):
        raise FundingRequestBlocked("Некорректный локальный план.")
    from services.growth_funding_account import lock_funding_account_observation
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        lock_funding_account_observation(conn, provider, now)
        now = _now()
        binding, observation = _planning_binding(actor_id, provider, account_id, currency, now, conn)
        _actor(actor_id)
        existing = conn.execute("SELECT * FROM growth_funding_requests WHERE requested_by=? AND idempotency_key=?",
                                (actor_id, idempotency_key)).fetchone()
        token = secrets.token_urlsafe(32)
        if existing is not None:
            row = _expiry(conn, dict(existing), now)
            if (row["request_kind"] != "planning_only" or row["capability_digest"] != binding or
                    (row["provider"], row["advertising_account_id"], row["amount_minor"], row["currency"]) !=
                    (provider, account_id, amount_minor, currency)):
                raise FundingRequestBlocked("Ключ уже привязан к другому плану или кабинету.")
            if row["status"] != "created" or row["confirmed_at"] is not None:
                return _public(row)
            result = _transition(conn, row, "created", now, "planning_preview_rotated", token_digest=_digest(token))
            return _public(result, token=token)
        active = conn.execute("""SELECT * FROM growth_funding_requests WHERE provider=? AND advertising_account_id=?
            AND status NOT IN ('expired','cancelled','failed','credited') ORDER BY created_at""", (provider, account_id)).fetchall()
        for prior in active:
            if _expiry(conn, dict(prior), now)["status"] not in {"expired", "cancelled", "failed", "credited"}:
                raise FundingRequestBlocked("Есть незавершённая запись кабинета. Сначала проверьте историю.")
        request_id = str(uuid4())
        conn.execute("""INSERT INTO growth_funding_requests(request_id,provider,advertising_account_id,amount_minor,currency,
            requested_by,idempotency_key,created_at,expires_at,status,capability_digest,confirmation_digest,confirmation_expires_at,
            version,request_kind,planning_observation_digest)
            VALUES(?,?,?,?,?,?,?,?,?,'created',?,?,?,1,'planning_only',?)""",
            (request_id, provider, account_id, amount_minor, currency, actor_id, idempotency_key,
             now.isoformat(), (now+_MAX_REQUEST_AGE).isoformat(), binding, _digest(token),
             (now+_MAX_CONFIRMATION_AGE).isoformat(), observation))
        result = _snapshot(conn, request_id, actor_id)
        _history(conn, result, now, "planning_preview_local_only")
        return _public(result, token=token)


def confirm_funding_plan(*, actor_id: int, request_id: str, confirmation_token: str) -> dict[str, Any]:
    """One explicit local cabinet navigation; never admit or execute payment."""
    _actor(actor_id)
    if not isinstance(confirmation_token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", confirmation_token):
        raise FundingRequestBlocked("Некорректное подтверждение.")
    from services.growth_funding_account import lock_funding_account_observation
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        prior = _snapshot(conn, request_id, actor_id)
        if prior["request_kind"] != "planning_only":
            raise FundingRequestBlocked("Это не локальный план.")
        lock_funding_account_observation(conn, prior["provider"], now)
        now = _now()
        row = _expiry(conn, prior, now)
        if row["status"] != "created" or row["confirmed_at"] is not None:
            _actor(actor_id)
            # One-time confirmation cannot be replayed into another handoff.
            return _public(row)
        binding, observation = _planning_binding(actor_id, row["provider"], row["advertising_account_id"], row["currency"], now, conn)
        _actor(actor_id)
        if binding != row["capability_digest"] or not secrets.compare_digest(
                row["confirmation_digest"] or "", _digest(confirmation_token)):
            raise FundingRequestBlocked("Подтверждение устарело или кабинет изменился.")
        if conn.execute("""UPDATE growth_funding_requests SET confirmation_digest=NULL,confirmation_expires_at=NULL,
                confirmed_at=?,planning_handoff_digest=?,version=version+1
                WHERE request_id=? AND requested_by=? AND version=? AND request_kind='planning_only' AND status='created'""",
                (now.isoformat(), observation, request_id, actor_id, row["version"])).rowcount != 1:
            raise FundingRequestBlocked("План изменился.")
        result = _snapshot(conn, request_id, actor_id)
        _history(conn, result, now, "planning_generic_cabinet_handoff")
        return _public(result, fresh_handoff=True)


def confirm_funding_request(*, actor_id: int, request_id: str, confirmation_token: str) -> dict[str, Any]:
    _actor(actor_id)
    now = _now()
    if not isinstance(confirmation_token, str) or len(confirmation_token) > 128:
        raise FundingRequestBlocked("Некорректное подтверждение.")
    # Provider capability read happens before transaction/lock; verify exact
    # immutable request again under lock. No provider mutation here.
    with db() as conn:
        prior = _snapshot(conn, request_id, actor_id)
    if prior["request_kind"] != "provider_validated":
        raise FundingRequestBlocked("Локальный план не является подтверждённым запросом провайдера.")
    capability, url, _ = _capability(prior["provider"], prior["advertising_account_id"], prior["amount_minor"], prior["currency"], now)
    _actor(actor_id)
    with db() as conn, tx(conn):
        _lock(conn, now)
        row = _expiry(conn, _snapshot(conn, request_id, actor_id), now)
        if row["status"] != "validated":
            return _public(row, fresh_handoff=(row["capability_digest"] == capability))
        if (row["capability_digest"] != capability or not secrets.compare_digest(
                row["confirmation_digest"] or "", _digest(confirmation_token))):
            raise FundingRequestBlocked("Подтверждение устарело или не соответствует запросу.")
        return _public(_transition(conn, row, "manual_provider_payment_required", now,
                                   "official_cabinet_handoff_confirmed", url=url), fresh_handoff=True)


def read_funding_request(*, actor_id: int, request_id: str) -> dict[str, Any]:
    _actor(actor_id)
    with db() as conn, tx(conn):
        _lock(conn, _now())
        row = _snapshot(conn, request_id, actor_id)
        now = _now()
        if _history_projection(conn, row, now) is None:
            raise FundingRequestBlocked("История запроса не подтверждена.")
        if row.get("request_kind") == "planning_only":
            # Use the same provider-specific observation owner and lock order
            # as preparation and confirmation. Time may advance while waiting.
            from services.growth_funding_account import lock_funding_account_observation
            lock_funding_account_observation(conn, row["provider"], now)
            now = _now()
            row = _expiry(conn, row, now)
            _actor(actor_id)
            if row["status"] == "created" and row["confirmed_at"] is not None:
                try:
                    binding, _ = _planning_binding(actor_id, row["provider"], row["advertising_account_id"],
                                                   row["currency"], now, conn)
                    _actor(actor_id)
                    row = _expiry(conn, row, _now())
                    return _status_readback(conn, row, fresh_handoff=(binding == row["capability_digest"]))
                except FundingRequestBlocked:
                    pass
            return _status_readback(conn, row)
        row = _expiry(conn, row, now)
        _actor(actor_id)
        if row["status"] in {"manual_provider_payment_required", "awaiting_payment"}:
            try:
                # The current capability owner is local and fail-closed. No
                # provider transaction query, invoice or payment is performed.
                capability, _, _ = _capability(row["provider"], row["advertising_account_id"],
                                                 row["amount_minor"], row["currency"], _now())
                _actor(actor_id)
                row = _expiry(conn, row, _now())
                return _status_readback(conn, row, fresh_handoff=(capability == row["capability_digest"]))
            except FundingRequestBlocked:
                pass
        _actor(actor_id)
        return _status_readback(conn, row)


def list_funding_requests(*, actor_id: int, limit: int = 20) -> list[dict[str, Any]]:
    _actor(actor_id)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise FundingRequestBlocked("Некорректный размер истории.")
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        rows = conn.execute("SELECT * FROM growth_funding_requests WHERE requested_by=? "
                            "ORDER BY created_at DESC,request_id DESC LIMIT ?", (actor_id, limit)).fetchall()
        items = [_historical_readback(conn, dict(row), now) for row in rows]
        _actor(actor_id)
        return items


def read_funding_attention(*, actor_id: int, cursor: str | None = None, limit: int = 5) -> dict[str, Any]:
    """Owner-scoped outstanding handoffs, independent of recent history.

    Keyset paging remains stable even if a prior page's request was resolved.
    Never disclose another actor's cursor or an official payment handoff URL.
    """
    _actor(actor_id)
    if type(limit) is not int or not 1 <= limit <= 20 or (cursor is not None and
            (not isinstance(cursor, str) or not _ID.fullmatch(cursor))):
        raise FundingRequestBlocked("Некорректная страница сверки.")
    statuses = tuple(sorted(_UNRESOLVED))
    placeholders = ",".join("?" for _ in statuses)
    with db() as conn, tx(conn):
        _lock(conn, _now())
        now = _now()
        after = _snapshot(conn, cursor, actor_id) if cursor is not None else None
        scope = (actor_id, *statuses)
        total = conn.execute(f"""SELECT COUNT(*) AS n FROM growth_funding_requests
            WHERE requested_by=? AND status IN ({placeholders})""", scope).fetchone()["n"]  # nosec B608 - fixed status set
        rows = conn.execute(f"""SELECT * FROM growth_funding_requests
            WHERE requested_by=? AND status IN ({placeholders})
              AND (?=0 OR created_at>? OR (created_at=? AND request_id>?))
            ORDER BY created_at,request_id LIMIT ?""",  # nosec B608 - fixed status set
            (*scope, int(after is not None), after["created_at"] if after else "",
             after["created_at"] if after else "", after["request_id"] if after else "", limit+1)).fetchall()
        items = [_historical_readback(conn, dict(row), now) for row in rows[:limit]]
        _actor(actor_id)
        return {"count": int(total), "items": items,
                "next_cursor": items[-1]["request_id"] if len(rows) > limit else None}


# Only existing owner-produced reasons can become an administrative claim.
_HISTORY_REASONS = {
    "validated_local_only": ("provider_validated", "validated"),
    "confirmation_rotated": ("provider_validated", "validated"),
    "official_cabinet_handoff_confirmed": ("provider_validated", "manual_provider_payment_required"),
    "verification_requested_not_payment_proof": ("provider_validated", "verification_pending"),
    "handoff_expired_payment_unknown": ("provider_validated", "reconciliation_required"),
    "exact_provider_proof_unavailable": ("provider_validated", "reconciliation_required"),
    "exact_provider_transaction_verified": ("provider_validated", "credited"),
    "local_request_cancelled": ("provider_validated", "cancelled"),
    "planning_preview_local_only": ("planning_only", "planning_local_only"),
    "planning_preview_rotated": ("planning_only", "planning_local_only"),
    "planning_generic_cabinet_handoff": ("planning_only", "planning_handoff_local_only"),
    "local_plan_cancelled_not_payment": ("planning_only", "cancelled"),
    "local_plan_expired": ("planning_only", "expired"),
    "confirmation_expired": (None, "expired"),
}


_HISTORY_TRANSITIONS = {
    "planning_only": (("planning_local_only", "planning_local_only"),
        ("planning_local_only", "planning_handoff_local_only"), ("planning_local_only", "cancelled"),
        ("planning_local_only", "expired"), ("planning_handoff_local_only", "cancelled"),
        ("planning_handoff_local_only", "expired")),
    "provider_validated": (("validated", "validated"), ("validated", "cancelled"), ("validated", "expired"),
        ("validated", "manual_provider_payment_required"), ("manual_provider_payment_required", "verification_pending"),
        ("manual_provider_payment_required", "reconciliation_required"), ("verification_pending", "credited"),
        ("verification_pending", "reconciliation_required"), ("reconciliation_required", "credited")),
}


def _history_time(raw: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    return value if _utc(value) else None


def _history_entry(raw: Any, *, kind: str, created: datetime, now: datetime) -> dict[str, Any] | None:
    row = dict(raw)
    stamp = _history_time(row.get("observed_at"))
    reason_code = row.get("reason")
    reason = _HISTORY_REASONS.get(reason_code) if isinstance(reason_code, str) else None
    if (type(row.get("version")) is not int or row["version"] <= 0 or stamp is None
            or not created <= stamp <= now or reason is None
            or reason[0] not in {None, kind} or reason[1] != row.get("status")):
        return None
    return {key: row[key] for key in ("version", "status", "observed_at", "reason")}


def _history_projection(conn: Any, row: dict[str, Any], now: datetime) -> dict[str, Any] | None:
    """Validate the current exact local record against its owned transition chain.

    Count/min/max and the reason/status allowlist are checked before paging;
    no foreign reason, arbitrary text, token, external transaction, or cabinet
    identifier is projected into the private history UI.
    """
    kind = row.get("request_kind")
    created = _history_time(row.get("created_at"))
    expires = _history_time(row.get("expires_at"))
    if (kind not in {"planning_only", "provider_validated"} or created is None or expires is None
            or not created <= now or expires <= created or row.get("provider") not in _PROVIDERS
            or type(row.get("amount_minor")) is not int or not 0 < row["amount_minor"] < 2**63
            or not isinstance(row.get("currency"), str) or not _CURRENCY.fullmatch(row["currency"])
            or type(row.get("version")) is not int or not 0 < row["version"] < 2**63-1):
        return None
    confirmation_expiry = _history_time(row.get("confirmation_expires_at"))
    if row.get("confirmation_expires_at") is not None and (confirmation_expiry is None or confirmation_expiry < created):
        return None
    allowed = [(reason, status) for reason, (required, status) in _HISTORY_REASONS.items() if required in {None, kind}]
    predicate = " OR ".join("(reason=? AND status=?)" for _ in allowed)
    scope = (row["request_id"], row["requested_by"])
    counts = conn.execute(f"""
        SELECT COUNT(*) AS n,MIN(version) AS first_version,MAX(version) AS last_version,
               SUM(CASE WHEN actor_id<>? OR NOT ({predicate}) THEN 1 ELSE 0 END) AS conflicts
        FROM growth_funding_request_history WHERE request_id=?
        """, (row["requested_by"], *(value for pair in allowed for value in pair), row["request_id"])).fetchone()  # nosec B608 - fixed owner reason/status pairs
    if (int(counts["n"]) != row["version"] or counts["first_version"] != 1
            or counts["last_version"] != row["version"] or counts["conflicts"] != 0):
        return None
    transitions = _HISTORY_TRANSITIONS[kind]
    transition_sql = " OR ".join("(p.status=? AND h.status=?)" for _ in transitions)
    first = "planning_local_only" if kind == "planning_only" else "validated"
    if conn.execute(f"""SELECT 1 FROM growth_funding_request_history h
        LEFT JOIN growth_funding_request_history p ON p.request_id=h.request_id AND p.version=h.version-1
        WHERE h.request_id=? AND ((h.version=1 AND h.status<>?) OR
             (h.version>1 AND (p.version IS NULL OR p.observed_at>h.observed_at OR NOT ({transition_sql}))))
        LIMIT 1""", (row["request_id"], first, *(value for pair in transitions for value in pair))).fetchone() is not None:  # nosec B608 - fixed owner state pairs
        return None
    head = conn.execute("""SELECT version,status,observed_at,reason FROM growth_funding_request_history
        WHERE request_id=? AND actor_id=? ORDER BY version DESC LIMIT 1""", scope).fetchone()
    last = _history_entry(head, kind=kind, created=created, now=now) if head is not None else None
    if last is None or last["version"] != row["version"] or last["status"] != _display_status(row):
        return None
    handoff = conn.execute("""SELECT observed_at FROM growth_funding_request_history WHERE request_id=? AND actor_id=?
        AND status IN ('manual_provider_payment_required','planning_handoff_local_only') LIMIT 2""", scope).fetchall()
    confirmed = _history_time(row.get("confirmed_at"))
    if (row.get("confirmed_at") is None and handoff or row.get("confirmed_at") is not None and
            (confirmed is None or len(handoff) != 1 or handoff[0]["observed_at"] != row["confirmed_at"])):
        return None
    if last["status"] == "credited":
        credited = _history_time(row.get("credited_at"))
        if (kind != "provider_validated" or last["reason"] != "exact_provider_transaction_verified"
                or confirmed is None or credited is None or not created <= confirmed <= credited <= now
                or credited > datetime.fromisoformat(last["observed_at"])
                or any(not isinstance(row.get(key), str) or not _HEX.fullmatch(row[key])
                       for key in ("external_transaction_digest", "evidence_digest"))):
            return None
    elif any(row.get(key) is not None for key in ("external_transaction_digest", "evidence_digest", "credited_at")):
        return None
    return {"request_id": row["request_id"], "provider": row["provider"], "amount_minor": row["amount_minor"],
            "currency": row["currency"], "request_kind": kind, "created_at": row["created_at"],
            "status": last["status"], "version": row["version"]}


def _status_readback(conn: Any, row: dict[str, Any], *, fresh_handoff: bool = False) -> dict[str, Any]:
    now = _now()
    if _history_projection(conn, row, now) is None:
        raise FundingRequestBlocked("История запроса не подтверждена.")
    row = _expiry(conn, row, now)
    if _history_projection(conn, row, now) is None:
        raise FundingRequestBlocked("История запроса не подтверждена.")
    _actor(row["requested_by"])
    return _public(row, fresh_handoff=fresh_handoff)


def _historical_readback(conn: Any, row: dict[str, Any], now: datetime) -> dict[str, Any]:
    if _history_projection(conn, row, now) is None:
        return {"complete": False, "request_id": row["request_id"]}
    row = _expiry(conn, row, now)
    if _history_projection(conn, row, now) is None:
        return {"complete": False, "request_id": row["request_id"]}
    return _public(row)


def read_funding_history_page(*, actor_id: int, cursor: str | None = None, limit: int = 5) -> dict[str, Any]:
    """All owner records, including expired and resolved ones, newest first."""
    _actor(actor_id)
    if type(limit) is not int or not 1 <= limit <= 20 or (cursor is not None and
            (not isinstance(cursor, str) or not _ID.fullmatch(cursor))):
        raise FundingRequestBlocked("Некорректная страница истории.")
    with db() as conn, tx(conn):
        _lock(conn, _now())
        now = _now()
        after = _snapshot(conn, cursor, actor_id) if cursor is not None else None
        if after is not None:
            cursor_time = _history_time(after["created_at"])
            if cursor_time is None or cursor_time > now:
                raise FundingRequestBlocked("Некорректная страница истории.")
        rows = conn.execute("""SELECT * FROM growth_funding_requests WHERE requested_by=?
            AND (?=0 OR created_at<? OR (created_at=? AND request_id<?))
            ORDER BY created_at DESC,request_id DESC LIMIT ?""",
            (actor_id, int(after is not None), after["created_at"] if after else "",
             after["created_at"] if after else "", after["request_id"] if after else "", limit+1)).fetchall()
        items = []
        for raw in rows[:limit]:
            row = dict(raw)
            projection = _history_projection(conn, row, now)
            if projection is not None:
                row = _expiry(conn, row, now)
                projection = _history_projection(conn, row, now)
            items.append({"complete": True, **projection} if projection is not None else
                         {"complete": False, "request_id": row["request_id"]})
        _actor(actor_id)
        return {"items": items, "next_cursor": items[-1]["request_id"] if len(rows) > limit else None}


def read_funding_timeline(*, actor_id: int, request_id: str, before_version: int | None = None,
                          limit: int = 8) -> dict[str, Any]:
    """A bounded exact owned transition-history page, not another payment check."""
    _actor(actor_id)
    if type(limit) is not int or not 1 <= limit <= 20 or (before_version is not None and
            (type(before_version) is not int or before_version <= 1)):
        raise FundingRequestBlocked("Некорректная страница запроса.")
    incomplete = {"complete": False, "request_id": request_id, "items": [], "next_version": None}
    with db() as conn, tx(conn):
        _lock(conn, _now())
        now = _now()
        row = _snapshot(conn, request_id, actor_id)
        projection = _history_projection(conn, row, now)
        if projection is not None:
            row = _expiry(conn, row, now)
            projection = _history_projection(conn, row, now)
        if projection is None:
            _actor(actor_id)
            return incomplete
        if before_version is not None and before_version > row["version"]:
            raise FundingRequestBlocked("Страница запроса изменилась.")
        bound = before_version if before_version is not None else row["version"] + 1
        raw_rows = conn.execute("""SELECT version,status,observed_at,reason FROM growth_funding_request_history
            WHERE request_id=? AND actor_id=? AND version<? ORDER BY version DESC LIMIT ?""",
            (request_id, actor_id, bound, limit+1)).fetchall()
        created = _history_time(row["created_at"])
        assert created is not None
        items = []
        last_at = now
        for index, raw in enumerate(raw_rows):
            item = _history_entry(raw, kind=row["request_kind"], created=created, now=now)
            stamp = _history_time(item["observed_at"]) if item is not None else None
            if (item is None or stamp is None or stamp > last_at or item["version"] != bound-1-index):
                _actor(actor_id)
                return incomplete
            last_at = stamp
            items.append(item)
        if not items:
            _actor(actor_id)
            return incomplete
        if len(items) > limit:
            items = items[:limit]
            next_version = items[-1]["version"]
        else:
            next_version = None
        _actor(actor_id)
        return {"complete": True, "request": projection, "items": items, "next_version": next_version}


def read_funding_request_history(*, actor_id: int, request_id: str) -> list[dict[str, Any]]:
    _actor(actor_id)
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        _expiry(conn, _snapshot(conn, request_id, actor_id), now)
        rows = conn.execute("SELECT version,status,observed_at,reason FROM growth_funding_request_history "
                            "WHERE request_id=? AND actor_id=? ORDER BY version DESC LIMIT 100",
                            (request_id, actor_id)).fetchall()
        _actor(actor_id)
        return [dict(row) for row in rows]


def cancel_funding_request(*, actor_id: int, request_id: str) -> dict[str, Any]:
    _actor(actor_id)
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        row = _expiry(conn, _snapshot(conn, request_id, actor_id), now)
        if row["status"] not in {"created", "validated", "cancelled", "expired"}:
            raise FundingRequestBlocked("После перехода в кабинет нужна сверка, не отмена платежа.")
        if row["status"] in {"created", "validated"}:
            row = _transition(conn, row, "cancelled", now, "local_plan_cancelled_not_payment" if row.get("request_kind") == "planning_only" else "local_request_cancelled")
        return _public(row)


def mark_funding_verification_pending(*, actor_id: int, request_id: str) -> dict[str, Any]:
    _actor(actor_id)
    now = _now()
    with db() as conn, tx(conn):
        _lock(conn, now)
        row = _expiry(conn, _snapshot(conn, request_id, actor_id), now)
        if row.get("request_kind") == "planning_only":
            raise FundingRequestBlocked("Локальный план не подтверждает оплату и не допускает сверку конкретного платежа.")
        if row["status"] in {"manual_provider_payment_required", "awaiting_payment"}:
            row = _transition(conn, row, "verification_pending", now, "verification_requested_not_payment_proof")
        elif row["status"] not in {"verification_pending", "reconciliation_required", "credited"}:
            raise FundingRequestBlocked("Запрос ещё не допускает сверку.")
        return _public(row)


def read_provider_funding_evidence(request: dict[str, Any]) -> FundingProviderEvidence | None:
    # No verified provider transaction/invoice correlation contract for current
    # cabinets. Never interpret a balance difference or redirect as evidence.
    return None


def _exact_evidence(e: Any, row: dict[str, Any], now: datetime) -> bool:
    return (row.get("request_kind", "provider_validated") == "provider_validated" and isinstance(e, FundingProviderEvidence) and e.provider == row["provider"] and e.account_id == row["advertising_account_id"]
            and e.request_id == row["request_id"] and type(e.amount_minor) is int and e.amount_minor == row["amount_minor"]
            and e.currency == row["currency"] and e.status == "credited" and isinstance(e.transaction_id, str)
            and bool(_ID.fullmatch(e.transaction_id)) and isinstance(e.evidence_digest, str) and bool(_HEX.fullmatch(e.evidence_digest))
            and _utc(e.credited_at) and _utc(e.observed_at) and isinstance(row["confirmed_at"], str)
            and datetime.fromisoformat(row["confirmed_at"]) <= e.credited_at <= e.observed_at <= now
            and e.observed_at >= now - _MAX_CONFIRMATION_AGE)


def verify_funding_request(*, actor_id: int, request_id: str) -> dict[str, Any]:
    _actor(actor_id)
    pending = mark_funding_verification_pending(actor_id=actor_id, request_id=request_id)
    if pending["status"] == "credited":
        return pending
    now = _now()
    evidence = None
    try:
        _, _, supports_transactions = _capability(pending["provider"], pending["account_id"],
                                                  pending["amount_minor"], pending["currency"], now)
        if supports_transactions:
            evidence = read_provider_funding_evidence(pending)
    except (FundingRequestBlocked, OSError, ValueError):
        pass
    # Only readback is permitted after ambiguity; never re-create an invoice,
    # charge, change budget, or retry a provider write.
    _actor(actor_id)
    checked = _now()
    with db() as conn, tx(conn):
        _lock(conn, checked)
        row = _snapshot(conn, request_id, actor_id)
        if row["status"] == "credited":
            return _public(row)
        if row["status"] not in {"verification_pending", "reconciliation_required"}:
            raise FundingRequestBlocked("Запрос изменился.")
        if _exact_evidence(evidence, row, checked):
            assert isinstance(evidence, FundingProviderEvidence)
            duplicate = conn.execute("SELECT request_id FROM growth_funding_requests WHERE provider=? AND advertising_account_id=? "
                                     "AND external_transaction_digest=?", (row["provider"], row["advertising_account_id"],
                                                                         _digest(evidence.transaction_id))).fetchone()
            if duplicate is None:
                return _public(_transition(conn, row, "credited", checked, "exact_provider_transaction_verified",
                                           evidence=evidence))
        if row["status"] == "reconciliation_required":
            return _public(row)
        return _public(_transition(conn, row, "reconciliation_required", checked, "exact_provider_proof_unavailable"))
