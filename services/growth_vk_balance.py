"""Verified VK funding observations under the existing advertising funding owner.

This state is a read-only provider snapshot, not a financial ledger, a funding
capability, or evidence that a specific request was credited. No payment API.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
import secrets
import sqlite3
from typing import Any

from services.db import db, tx
from services.growth_vk_oauth import OAuthBlocked, VKCredential, load_vk_oauth

_PREFIX = "growth_vk_balance_observation_v1:"
_LOCK = "growth_vk_balance_observation_lock_v1"
_MAX = 2**63 - 1
_HEX = re.compile(r"[0-9a-f]{64}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


def _credential_binding(account: str, credential: VKCredential) -> str:
    return _digest("vk-balance-credential:v1", account, credential.client_id, credential.access_token)


def _owner(actor_id: int) -> None:
    from services.growth_funding_requests import _actor
    from services.growth_provider_readiness import _owner as require_provider_owner
    _actor(actor_id)
    require_provider_owner(actor_id)


def _current(actor_id: int, account: str, expected: VKCredential | None = None) -> VKCredential | None:
    from services.growth_vk_campaigns import configuration_status
    _owner(actor_id)
    if (not re.fullmatch(r"[1-9][0-9]{0,17}", account) or
            account != os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
            or not configuration_status()["read_supported"]):
        return None
    try:
        credential = load_vk_oauth()
    except (OAuthBlocked, OSError, ValueError):
        return None
    if not credential.read_allowed or expected is not None and credential != expected:
        return None
    return credential


def observation_lock(conn: Any, now: datetime) -> None:
    conn.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_LOCK, "locked", int(now.timestamp())))


def _key(account: str) -> str:
    return _PREFIX + _digest("vk-account:v1", account)


def _read(conn: Any, account: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT value FROM engine_state WHERE key=?", (_key(account),)).fetchone()
    if row is None:
        return None
    raw = row["value"]
    if not isinstance(raw, str) or len(raw) > 4096:
        return {"conflict": True}
    try:
        from services.growth_yandex_oauth import _unique_pairs
        value = json.loads(raw, object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        return {"conflict": True}
    return value if isinstance(value, dict) else {"conflict": True}


def _facts(value: dict[str, Any]) -> str:
    return _digest("vk-nominal-balance:v1", value["account_digest"], value["provider_account_digest"],
                   value["amount_minor"], value["held_minor"], value["currency"],
                   value["observed_at"], value["credential_digest"])


def _valid(value: dict[str, Any], account: str) -> bool:
    try:
        observed = datetime.fromisoformat(value["observed_at"])
        return (value["account_digest"] == _digest("vk-account:v1", account)
                and value["conflict"] is False
                and all(isinstance(value[k], str) and _HEX.fullmatch(value[k])
                        for k in ("provider_account_digest", "credential_digest", "evidence_digest"))
                and value["currency"] == "RUB"
                and type(value["amount_minor"]) is int and -_MAX <= value["amount_minor"] <= _MAX
                and type(value["held_minor"]) is int and 0 <= value["held_minor"] <= _MAX
                and observed.utcoffset() == timedelta(0)
                and secrets.compare_digest(_facts(value), value["evidence_digest"]))
    except (KeyError, TypeError, ValueError):
        return False


def _unknown(state: str = "ACCOUNT_UNVERIFIED") -> dict[str, Any]:
    return {"state": state, "amount_minor": None, "held_minor": None, "currency": None,
            "observed_at": None, "financial_write_authorized": False, "credited_request_proven": False}


def _public(value: dict[str, Any], *, fresh: bool = False) -> dict[str, Any]:
    return {**_unknown("OBSERVED" if fresh else "HISTORICAL_OBSERVATION"),
            **{key: value[key] for key in ("amount_minor", "held_minor", "currency", "observed_at")}}


def _store(conn: Any, account: str, value: dict[str, Any], now: datetime) -> None:
    conn.execute("INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (_key(account), json.dumps(value, separators=(",", ":")), int(now.timestamp())))


def record_vk_balance(actor_id: int, account: str, provider_account_id: int,
                      balance: dict[str, Any], credential: VKCredential) -> dict[str, Any]:
    """Record only exact protected explicit debt-neutral provider observation."""
    if _current(actor_id, account, credential) is None:
        raise PermissionError("Конфигурация VK изменилась.")
    observed = _now()
    if type(provider_account_id) is not int or not 0 < provider_account_id <= _MAX:
        return _unknown()
    value: dict[str, Any] = {"account_digest": _digest("vk-account:v1", account),
             "provider_account_digest": _digest("vk-financial-account:v1", provider_account_id),
             "amount_minor": balance.get("amount_minor"), "held_minor": balance.get("held_minor"),
             "currency": balance.get("currency"), "observed_at": balance.get("observed_at"),
             "credential_digest": _credential_binding(account, credential), "conflict": False}
    try:
        value["evidence_digest"] = _facts(value)
        at = datetime.fromisoformat(value["observed_at"])
    except (TypeError, ValueError):
        return _unknown()
    if not _valid(value, account) or not timedelta(0) <= observed - at <= timedelta(minutes=2):
        return _unknown()
    with db() as conn, tx(conn):
        observation_lock(conn, observed)
        if _current(actor_id, account, credential) is None:
            raise PermissionError("Конфигурация VK изменилась.")
        prior = _read(conn, account)
        if prior is not None and (not _valid(prior, account) or
                                  prior["provider_account_digest"] != value["provider_account_digest"]):
            _store(conn, account, {"conflict": True}, observed)
            result = _unknown("ACCOUNT_ID_CHANGED")
        elif prior is not None and datetime.fromisoformat(prior["observed_at"]) >= at:
            result = _public(prior) if prior["credential_digest"] == value["credential_digest"] else _unknown()
        else:
            _store(conn, account, value, observed)
            result = _public(value, fresh=True)
    if _current(actor_id, account, credential) is None:
        raise PermissionError("Конфигурация VK изменилась.")
    return result


def _snapshot(actor_id: int, account: str, conn: Any = None) -> dict[str, Any] | None:
    credential = _current(actor_id, account)
    if credential is None:
        return None
    try:
        if conn is None:
            with db() as connection:
                row = _read(connection, account)
        else:
            row = _read(conn, account)
    except (sqlite3.Error, OSError):
        return None
    if _current(actor_id, account, credential) is None:
        return None
    if row is not None and row.get("conflict") is True:
        return row
    if row is None or not _valid(row, account) or row["credential_digest"] != _credential_binding(account, credential):
        return None
    return row


def read_vk_balance_snapshot(actor_id: int) -> dict[str, Any]:
    account = os.getenv("GROWTH_VK_ADS_ACCOUNT_ID", "").strip()
    row = _snapshot(actor_id, account)
    if row is None:
        return _unknown()
    if row.get("conflict") is True:
        return _unknown("ACCOUNT_ID_CHANGED")
    if datetime.fromisoformat(row["observed_at"]) > _now():
        return _unknown()
    return _public(row)


def read_vk_account_identity(actor_id: int, account: str, *, conn: Any = None,
                             now: datetime | None = None) -> dict[str, Any]:
    unavailable = {"state": "ACCOUNT_UNVERIFIED", "account_currency": None,
                   "observed_at": None, "identity_digest": None, "observation_digest": None}
    row = _snapshot(actor_id, account, conn)
    if row is None:
        return unavailable
    if row.get("conflict") is True:
        return {**unavailable, "state": "ACCOUNT_ID_CHANGED"}
    checked = now if now is not None else _now()
    observed = datetime.fromisoformat(row["observed_at"])
    if checked.utcoffset() != timedelta(0) or observed > checked:
        return unavailable
    binding = _digest("vk-funding-identity:v1", row["account_digest"], row["provider_account_digest"],
                      row["currency"], row["credential_digest"])
    return {"state": "RECENT_ACCOUNT_IDENTITY" if checked-observed <= timedelta(minutes=15) else "HISTORICAL_ACCOUNT_IDENTITY",
            "account_currency": row["currency"], "observed_at": row["observed_at"],
            "identity_digest": binding, "observation_digest": row["evidence_digest"]}


def probe_vk_funding_balance(actor_id: int) -> dict[str, Any]:
    from services.growth_vk_campaigns import probe_vk_readonly

    def observe(account: str, provider_id: int, balance: dict[str, Any], credential: VKCredential) -> dict[str, Any]:
        try:
            return record_vk_balance(actor_id, account, provider_id, balance, credential)
        except PermissionError:
            raise
        except (sqlite3.Error, OSError):
            return _unknown("OBSERVATION_UNAVAILABLE")

    snapshot = probe_vk_readonly(lambda: _owner(actor_id), observe_balance=observe)
    return snapshot.get("balance") or _unknown()
