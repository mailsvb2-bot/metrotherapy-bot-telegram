"""Read-only Direct Live4 AccountManagement/Get, subordinate to YandexCampaigns.

Official contract:
https://yandex.ru/dev/direct/doc/dg-v4/ru/live/AccountManagement_Get
https://yandex.ru/dev/direct/doc/dg-v4/ru/concepts/JSON

Amounts are decimal currency units, NOT v5 campaign micro-units. Only the
exact current configured login and one account identity are accepted. No
invoice, transfer, auto-topup, balance-derived spend or financial permission.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

from services.db import db, tx
from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, YandexCampaigns

_ENDPOINT = "https://api.direct.yandex.ru/live/v4/json/"
_CURRENCIES = frozenset({"RUB", "CHF", "EUR", "KZT", "TRY", "UAH", "USD", "BYN"})
_MAX_RESPONSE_BYTES = 65536
_MAX_MINOR = 2**63 - 1


@dataclass(frozen=True)
class DirectBalanceObservation:
    account_digest: str = field(repr=False)
    provider_account_id: int = field(repr=False)
    amount_minor: int
    currency: str
    observed_at: datetime


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _owner(staff_id: int) -> None:
    from services.growth_autopilot import _require_provider_report

    if type(staff_id) is not int or not 0 < staff_id <= _MAX_MINOR or not _require_provider_report(staff_id):
        raise PermissionError("Только владелец.")


def _adapter() -> YandexCampaigns:
    adapter = YandexCampaigns.from_env(refresh_if_expiring=False)
    # A manually constructed adapter is not a funding account identity check.
    if adapter.credential is None or adapter.credential.pending_reason or not adapter.credential.read_allowed:
        raise CampaignBlocked("OAuth Директа для проверки баланса не подтверждён.")
    return adapter


def _reauthorize(staff_id: int, prior: YandexCampaigns) -> None:
    _owner(staff_id)
    try:
        current = _adapter()
    except (CampaignBlocked, ValueError):
        raise PermissionError("Конфигурация изменилась.") from None
    if current != prior:
        raise PermissionError("Конфигурация изменилась.")


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _invalid_constant(_: str) -> Any:
    raise ValueError("nonfinite_json_number")


def _minor(value: Any) -> int:
    if type(value) is int:
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError("invalid_currency_amount")
    sign, digits, exponent = value.as_tuple()
    # Do exact integer arithmetic: Decimal context rounding could hide a
    # sub-minor remainder. Bound magnitude/exponent before exponentiation.
    if not isinstance(exponent, int) or not -20 <= exponent <= 20 or len(digits) > 38:
        raise ValueError("invalid_currency_amount")
    coefficient = int("".join(str(digit) for digit in digits))
    power = exponent + 2
    if power < 0:
        amount, remainder = divmod(coefficient, 10**(-power))
        if remainder:
            raise ValueError("fractional_minor_unit")
    else:
        amount = coefficient * 10**power
    amount = -amount if sign else amount
    if not -_MAX_MINOR <= amount <= _MAX_MINOR:
        raise ValueError("invalid_currency_amount")
    return amount


def _parse(raw: bytes, login: str) -> tuple[int, int, str]:
    data = json.loads(raw, parse_float=Decimal, parse_constant=_invalid_constant, object_pairs_hook=_unique_pairs)
    if (not isinstance(data, dict) or any(data.get(k) for k in ("error", "error_code", "Errors", "ActionsResult"))
            or not isinstance(data.get("data"), dict)):
        raise ValueError("unconfirmed_response")
    result = data["data"]
    rows = result.get("Accounts")
    if (any(result.get(k) for k in ("Errors", "ActionsResult", "error", "error_code", "LimitedBy"))
            or not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)):
        raise ValueError("unconfirmed_account")
    row = rows[0]
    account_id, currency = row.get("AccountID"), row.get("Currency")
    if (row.get("Login") != login or type(account_id) is not int or not 0 < account_id <= _MAX_MINOR
            or not isinstance(currency, str) or currency not in _CURRENCIES
            or any(row.get(k) for k in ("Errors", "ActionsResult", "error", "error_code"))):
        raise ValueError("unconfirmed_account")
    return account_id, _minor(row.get("Amount")), currency


def _read_live4(adapter: YandexCampaigns, authorize: Callable[[], None]) -> DirectBalanceObservation:
    authorize()
    token = adapter._oauth_access(write=False)
    try:
        # Exact official HTTPS endpoint and documented READ action, no redirect,
        # no retry, no secret in query/header/logs, no request-supplied account.
        response = requests.post(_ENDPOINT, json={
            "method": "AccountManagement", "param": {"Action": "Get", "SelectionCriteria": {"Logins": [adapter.account]}},
            "token": token, "locale": "ru",
        }, timeout=(3, 10), allow_redirects=False, stream=True)
        try:
            if response.status_code != 200:
                raise CampaignUnconfirmed("Ответ о балансе Директа не подтверждён.")
            parts = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                parts.extend(chunk)
                if len(parts) > _MAX_RESPONSE_BYTES:
                    raise CampaignUnconfirmed("Ответ о балансе Директа не подтверждён.")
            try:
                account_id, minor, currency = _parse(bytes(parts), adapter.account)
            except (ValueError, RecursionError, ArithmeticError):
                # Untrusted JSON/decimal input, not a transport retry.
                raise CampaignUnconfirmed("Ответ о балансе Директа не подтверждён.") from None
        finally:
            response.close()
    except requests.RequestException:
        # Never communicate provider payloads, credential values, or raw
        # transport exception text.
        raise CampaignUnconfirmed("Ответ о балансе Директа не подтверждён.") from None
    authorize()
    return DirectBalanceObservation(_digest(adapter.account), account_id, minor, currency, _now())


def _unknown(state: str) -> dict[str, Any]:
    return {"provider": "yandex_direct", "state": state, "amount_minor": None,
            "currency": None, "observed_at": None, "source": None,
            "financial_write_authorized": False, "credited_request_proven": False}


def _public(observed: Any, *, fresh: bool = False) -> dict[str, Any]:
    return {"provider": "yandex_direct", "state": "OBSERVED" if fresh else "HISTORICAL_OBSERVATION",
            "amount_minor": int(observed["amount_minor"]), "currency": observed["currency"],
            "observed_at": observed["observed_at"], "source": "observed_live4",
            "financial_write_authorized": False, "credited_request_proven": False}


def _record(observation: DirectBalanceObservation, actor_id: int) -> dict[str, Any]:
    observed_at = observation.observed_at.isoformat()
    # Hash only normalized non-secret facts, never whole provider body.
    digest = _digest(json.dumps([observation.account_digest, observation.provider_account_id,
                                 observation.amount_minor, observation.currency, observed_at],
                                separators=(",", ":")))
    with db() as conn, tx(conn):
        conn.execute("""INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            ("growth_direct_balance_observation_lock_v1", "locked", int(observation.observed_at.timestamp())))
        prior = conn.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?",
                             (observation.account_digest,)).fetchone()
        if prior is not None and (int(prior["provider_account_id"]) != observation.provider_account_id or prior["identity_conflict"]):
            # Even exact login is insufficient when the provider account ID has
            # changed. Never silently overwrite old identity evidence.
            conn.execute("UPDATE growth_direct_balance_observation SET identity_conflict=1 WHERE account_digest=?",
                         (observation.account_digest,))
            return _unknown("ACCOUNT_ID_CHANGED")
        if prior is not None and prior["observed_at"] >= observed_at:
            return _public(prior)
        conn.execute("""INSERT INTO growth_direct_balance_observation
            (account_digest,provider_account_id,amount_minor,currency,observed_at,observed_by,evidence_digest)
            VALUES(?,?,?,?,?,?,?) ON CONFLICT(account_digest) DO UPDATE SET
            amount_minor=excluded.amount_minor,currency=excluded.currency,observed_at=excluded.observed_at,
            observed_by=excluded.observed_by,evidence_digest=excluded.evidence_digest""",
            (observation.account_digest, observation.provider_account_id, observation.amount_minor,
             observation.currency, observed_at, actor_id, digest))
    return _public({"amount_minor": observation.amount_minor, "currency": observation.currency,
                    "observed_at": observed_at}, fresh=True)


def _probe_with_adapter(staff_id: int, adapter: YandexCampaigns) -> dict[str, Any]:
    try:
        observed = _read_live4(adapter, lambda: _reauthorize(staff_id, adapter))
    except (CampaignBlocked, CampaignUnconfirmed):
        _reauthorize(staff_id, adapter)
        return _unknown("PROVIDER_UNAVAILABLE")
    _reauthorize(staff_id, adapter)
    snapshot = _record(observed, staff_id)
    _reauthorize(staff_id, adapter)
    return snapshot


def probe_direct_balance(staff_id: int) -> dict[str, Any]:
    """Explicit owner action only. A successful response is an observation."""
    _owner(staff_id)
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return _unknown("CONFIGURATION_INVALID")
    return _probe_with_adapter(staff_id, adapter)


def probe_direct_funding_evidence(staff_id: int) -> dict[str, Any]:
    """Read fresh balance plus complete daily expense windows via the same adapter.

    Never background-polled and never submits a funding request. Forecast
    consumers may abstain while retaining independently verified balance facts.
    """
    _owner(staff_id)
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return {"balance": _unknown("CONFIGURATION_INVALID"), "reason": "BALANCE_UNAVAILABLE"}
    snapshot = _probe_with_adapter(staff_id, adapter)
    if snapshot["state"] != "OBSERVED" or snapshot["currency"] != "RUB":
        return {"balance": snapshot, "reason": "BALANCE_UNAVAILABLE"}
    observed_at = datetime.fromisoformat(snapshot["observed_at"])
    today = observed_at.astimezone(ZoneInfo("Europe/Moscow")).date()
    until = today - timedelta(days=1)
    since = until - timedelta(days=29)
    try:
        daily, weekly, campaigns = adapter.daily_account_spend(
            since, until, authorize=lambda: _reauthorize(staff_id, adapter))
    except (CampaignBlocked, CampaignUnconfirmed):
        _reauthorize(staff_id, adapter)
        return {"balance": snapshot, "reason": "SPEND_UNAVAILABLE"}
    _reauthorize(staff_id, adapter)
    checked = _now()
    if (not timedelta(0) <= checked - observed_at <= timedelta(seconds=120)
            or checked.astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        return {"balance": {**snapshot, "state": "HISTORICAL_OBSERVATION"}, "reason": "STALE_EVIDENCE"}
    # Another observer may have changed the provider account identity or
    # balance concurrently. Confirm the exact original canonical observation.
    latest = read_direct_balance_snapshot(staff_id)
    _reauthorize(staff_id, adapter)
    if latest != {**snapshot, "state": "HISTORICAL_OBSERVATION"}:
        return {"balance": latest, "reason": "BALANCE_CHANGED"}
    checked = _now()
    if (not timedelta(0) <= checked - observed_at <= timedelta(seconds=120)
            or checked.astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        return {"balance": latest, "reason": "STALE_EVIDENCE"}
    return {"balance": snapshot, "daily_spend_minor": daily, "weekly_commitments_minor": weekly,
            "campaigns_total": campaigns, "as_of": checked.isoformat(), "until": until, "reason": None}


def read_direct_balance_snapshot(staff_id: int) -> dict[str, Any]:
    """No provider call; old observation is never presented as current funds."""
    _owner(staff_id)
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return _unknown("CONFIGURATION_INVALID")
    _reauthorize(staff_id, adapter)
    with db() as conn:
        row = conn.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?",
                           (_digest(adapter.account),)).fetchone()
    _reauthorize(staff_id, adapter)
    if row is None:
        return _unknown("NOT_OBSERVED")
    return _unknown("ACCOUNT_ID_CHANGED") if row["identity_conflict"] else _public(row)
