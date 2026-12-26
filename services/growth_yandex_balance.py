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
import re
import secrets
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
    credential_digest: str = field(repr=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _credential_binding(adapter: YandexCampaigns) -> str:
    # Domain-separated one-way binding; raw credentials never enter storage
    # or the public view. A rotated capability requires a new observation.
    return _digest("metrotherapy:direct-balance-credential:v1\0" + adapter.account + "\0" + adapter.token)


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
    elif isinstance(value, str):
        # Live4 currently serializes Amount as a fixed decimal string on
        # verified RUB accounts. Do not accept whitespace, exponent notation,
        # excessive digits, non-canonical leading zeroes or sub-minor units.
        if not re.fullmatch(r"-?(?:0|[1-9][0-9]{0,18})(?:\.[0-9]{1,2})?", value):
            raise ValueError("invalid_currency_amount")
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
    if (any(result.get(k) for k in ("Errors", "error", "error_code", "LimitedBy"))
            or ("ActionsResult" in result and result["ActionsResult"] != [])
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
    return DirectBalanceObservation(_digest(adapter.account), account_id, minor, currency, _now(), _credential_binding(adapter))


def _unknown(state: str) -> dict[str, Any]:
    return {"provider": "yandex_direct", "state": state, "amount_minor": None,
            "currency": None, "observed_at": None, "source": None,
            "financial_write_authorized": False, "credited_request_proven": False}


def _public(observed: Any, *, fresh: bool = False) -> dict[str, Any]:
    return {"provider": "yandex_direct", "state": "OBSERVED" if fresh else "HISTORICAL_OBSERVATION",
            "amount_minor": int(observed["amount_minor"]), "currency": observed["currency"],
            "observed_at": observed["observed_at"], "source": "observed_live4",
            "financial_write_authorized": False, "credited_request_proven": False}


def _observation_lock(conn: Any, observed_at: datetime) -> None:
    conn.execute("""INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        ("growth_direct_balance_observation_lock_v1", "locked", int(observed_at.timestamp())))


def _record(observation: DirectBalanceObservation, actor_id: int) -> dict[str, Any]:
    observed_at = observation.observed_at.isoformat()
    # Hash only normalized non-secret facts, never whole provider body.
    digest = _digest(json.dumps([observation.account_digest, observation.provider_account_id,
                                 observation.amount_minor, observation.currency, observed_at],
                                separators=(",", ":")))
    with db() as conn, tx(conn):
        _observation_lock(conn, observation.observed_at)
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
            (account_digest,provider_account_id,amount_minor,currency,observed_at,observed_by,evidence_digest,credential_digest)
            VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(account_digest) DO UPDATE SET
            amount_minor=excluded.amount_minor,currency=excluded.currency,observed_at=excluded.observed_at,
            observed_by=excluded.observed_by,evidence_digest=excluded.evidence_digest,credential_digest=excluded.credential_digest""",
            (observation.account_digest, observation.provider_account_id, observation.amount_minor,
             observation.currency, observed_at, actor_id, digest, observation.credential_digest))
    return _public({"amount_minor": observation.amount_minor, "currency": observation.currency,
                    "observed_at": observed_at}, fresh=True)


def _probe_with_adapter(staff_id: int, adapter: YandexCampaigns, *, extra_authorize: Callable[[], None] | None = None) -> dict[str, Any]:
    def authorize() -> None:
        _reauthorize(staff_id, adapter)
        if extra_authorize is not None:
            extra_authorize()
    try:
        observed = _read_live4(adapter, authorize)
    except (CampaignBlocked, CampaignUnconfirmed):
        authorize()
        return _unknown("PROVIDER_UNAVAILABLE")
    authorize()
    snapshot = _record(observed, staff_id)
    authorize()
    return snapshot


def probe_direct_balance(staff_id: int) -> dict[str, Any]:
    """Explicit owner action only. A successful response is an observation."""
    _owner(staff_id)
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return _unknown("CONFIGURATION_INVALID")
    return _probe_with_adapter(staff_id, adapter)


def probe_direct_funding_evidence(staff_id: int, *, extra_authorize: Callable[[], None] | None = None) -> dict[str, Any]:
    """Read fresh balance plus complete daily expense windows via the same adapter.

    Explicit owner read or separately enabled, consent-bound scheduled read.
    Never submits a funding request. Missing evidence remains unknown.
    """
    _owner(staff_id)
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return {"balance": _unknown("CONFIGURATION_INVALID"), "reason": "BALANCE_UNAVAILABLE"}
    def authorize() -> None:
        _reauthorize(staff_id, adapter)
        if extra_authorize is not None:
            extra_authorize()
    snapshot = _probe_with_adapter(staff_id, adapter, extra_authorize=extra_authorize)
    if snapshot["state"] != "OBSERVED" or snapshot["currency"] != "RUB":
        return {"balance": snapshot, "reason": "BALANCE_UNAVAILABLE"}
    observed_at = datetime.fromisoformat(snapshot["observed_at"])
    today = observed_at.astimezone(ZoneInfo("Europe/Moscow")).date()
    until = today - timedelta(days=1)
    since = until - timedelta(days=29)
    try:
        daily, weekly, campaigns = adapter.daily_account_spend(
            since, until, authorize=authorize)
    except (CampaignBlocked, CampaignUnconfirmed):
        authorize()
        return {"balance": snapshot, "reason": "SPEND_UNAVAILABLE"}
    authorize()
    checked = _now()
    if (not timedelta(0) <= checked - observed_at <= timedelta(seconds=120)
            or checked.astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        return {"balance": {**snapshot, "state": "HISTORICAL_OBSERVATION"}, "reason": "STALE_EVIDENCE"}
    # Another observer may have changed the provider account identity or
    # balance concurrently. Confirm the exact original canonical observation.
    latest = read_direct_balance_snapshot(staff_id)
    authorize()
    if latest != {**snapshot, "state": "HISTORICAL_OBSERVATION"}:
        return {"balance": latest, "reason": "BALANCE_CHANGED"}
    checked = _now()
    if (not timedelta(0) <= checked - observed_at <= timedelta(seconds=120)
            or checked.astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        return {"balance": latest, "reason": "STALE_EVIDENCE"}
    # Bind this internal evidence to the exact persisted observation. Neither
    # the configured login nor this binding is rendered in the admin view.
    account_digest = _digest(adapter.account)
    with db() as conn:
        row = conn.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?", (account_digest,)).fetchone()
    authorize()
    checked = _now()
    if row is None or row["identity_conflict"] or row["credential_digest"] != _credential_binding(adapter) or _public(row) != latest:
        return {"balance": latest, "reason": "BALANCE_CHANGED"}
    if (not timedelta(0) <= checked - observed_at <= timedelta(seconds=120)
            or checked.astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        return {"balance": latest, "reason": "STALE_EVIDENCE"}
    return {"balance": snapshot, "daily_spend_minor": daily, "weekly_commitments_minor": weekly,
            "campaigns_total": campaigns, "as_of": checked.isoformat(), "until": until, "reason": None,
            "account_digest": account_digest, "observation_digest": row["evidence_digest"]}


def read_direct_account_identity(staff_id: int, account_id: str, *, conn: Any = None,
                                 now: datetime | None = None) -> dict[str, Any]:
    """Read the exact sealed local Live4 account observation, never its financial permissions.

    An observed account currency is not a supported funding currency or
    provider acceptance of a proposed amount. No new provider call is made.
    """
    _owner(staff_id)
    unavailable = {"state": "ACCOUNT_UNVERIFIED", "account_currency": None,
                   "observed_at": None, "identity_digest": None, "observation_digest": None}
    try:
        adapter = _adapter()
    except (CampaignBlocked, ValueError):
        return unavailable
    if adapter.account != account_id:
        return unavailable
    _reauthorize(staff_id, adapter)
    def read_row(connection: Any) -> Any:
        return connection.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?",
                                  (_digest(adapter.account),)).fetchone()
    if conn is None:
        with db() as connection:
            row = read_row(connection)
    else:
        row = read_row(conn)
    _reauthorize(staff_id, adapter)
    if row is None:
        return unavailable
    if row["identity_conflict"]:
        return {**unavailable, "state": "ACCOUNT_ID_CHANGED"}
    values = dict(row)
    credential_digest = values.get("credential_digest")
    if not isinstance(credential_digest, str) or not secrets.compare_digest(credential_digest, _credential_binding(adapter)):
        return unavailable
    try:
        observed = datetime.fromisoformat(values["observed_at"])
    except (TypeError, ValueError):
        return unavailable
    checked = now if now is not None else _now()
    if (not isinstance(checked, datetime) or observed.utcoffset() != timedelta(0) or checked.utcoffset() != timedelta(0)
            or observed > checked or type(values["provider_account_id"]) is not int
            or not 0 < values["provider_account_id"] <= _MAX_MINOR or values["currency"] not in _CURRENCIES
            or type(values["amount_minor"]) is not int):
        return unavailable
    # Validate canonical persisted non-secret facts, and bind identity to
    # the exact credential that observed them, not only the configured login.
    expected = _digest(json.dumps([values["account_digest"], values["provider_account_id"], values["amount_minor"],
                                   values["currency"], values["observed_at"]], separators=(",", ":")))
    if expected != values["evidence_digest"]:
        return unavailable
    recent = checked-observed <= timedelta(minutes=15)
    binding = _digest(json.dumps([values["account_digest"], values["provider_account_id"], values["currency"], credential_digest], separators=(",", ":")))
    return {"state": "RECENT_ACCOUNT_IDENTITY" if recent else "HISTORICAL_ACCOUNT_IDENTITY",
            "account_currency": row["currency"], "observed_at": row["observed_at"],
            "identity_digest": binding, "observation_digest": expected}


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
