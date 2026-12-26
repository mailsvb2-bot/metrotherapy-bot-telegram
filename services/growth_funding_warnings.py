"""Existing funding owner's local warning policy and deduplicated evidence.

Explicit owner forecast reads or separately consent-bound scheduled reads may
record an episode. Existing messenger delivery owns independent attempts. No
checkout, automatic top-up, payment or budget mutation lives here.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

from services import growth_funding_requests as funding
from services import growth_yandex_balance as balance
from services.db import db, tx
from services.growth_yandex_campaigns import CampaignBlocked
from services.migrations._helpers import table_exists

_MAX = 10**12
_HEX = re.compile(r"[a-f0-9]{64}")


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _current_adapter(actor: int) -> Any:
    funding._actor(actor)
    try:
        return balance._adapter()
    except (CampaignBlocked, ValueError):
        return None


def _account(conn: Any, adapter: Any) -> Any:
    if adapter is None or not table_exists(conn, "growth_funding_warning_policy"):
        return None
    row = conn.execute("SELECT * FROM growth_direct_balance_observation WHERE account_digest=?",
                       (balance._digest(adapter.account),)).fetchone()
    return row if row is not None and not row["identity_conflict"] and row["currency"] == "RUB" else None


def _tag(row: Any) -> str:
    return _digest([row["account_digest"], row["provider_account_id"]])[:24]


def _key(row: Any) -> tuple[str, int]:
    return row["account_digest"], row["provider_account_id"]


def _policy(conn: Any, row: Any) -> Any:
    return conn.execute("""SELECT * FROM growth_funding_warning_policy WHERE account_digest=? AND provider_account_id=?
        ORDER BY version DESC LIMIT 1""", _key(row)).fetchone()


def _open(conn: Any, row: Any, version: int) -> Any:
    return conn.execute("""SELECT * FROM growth_funding_warning_evidence
        WHERE account_digest=? AND provider_account_id=? AND policy_version=? AND closed_at IS NULL""",
        (*_key(row), version)).fetchone()


def _public(policy: Any, row: Any, active: Any) -> dict[str, Any]:
    return {"available": row is not None, "account_tag": _tag(row) if row is not None else None,
            "version": int(policy["version"]) if policy is not None else 0,
            "mode": policy["mode"] if policy is not None else "manual",
            "threshold_minor": policy["threshold_minor"] if policy is not None else None,
            "autotopup_enabled": False, "delivery_supported": False,
            "warning": {"reason": active["reason"], "as_of": active["as_of"],
                        "recommended_minor": active["recommended_minor"],
                        "notification_state": active["notification_state"], "dispatch_state": active["dispatch_state"]} if active is not None else None}


def read_warning_policy(actor_id: int) -> dict[str, Any]:
    adapter = _current_adapter(actor_id)
    try:
        with db() as conn:
            row = _account(conn, adapter)
            policy = _policy(conn, row) if row is not None else None
            active = _open(conn, row, policy["version"]) if policy is not None else None
            result = _public(policy, row, active)
        if adapter is not None:
            balance._reauthorize(actor_id, adapter)
        funding._actor(actor_id)
        return result
    except PermissionError:
        funding._actor(actor_id)
        return _public(None, None, None)
    except (sqlite3.Error, OSError):
        return _public(None, None, None)


def change_warning_policy(actor_id: int, *, mode: str, threshold_minor: int | None,
                          expected_version: int, account_tag: str) -> dict[str, Any]:
    if (mode not in {"manual", "recommend"} or type(expected_version) is not int or expected_version < 0
            or not isinstance(account_tag, str) or not re.fullmatch(r"[a-f0-9]{24}", account_tag)
            or (threshold_minor is not None and (type(threshold_minor) is not int or not 0 < threshold_minor <= _MAX))):
        raise ValueError("invalid warning policy")
    adapter = _current_adapter(actor_id)
    now = balance._now()
    with db() as conn, tx(conn):
        balance._observation_lock(conn, now)
        row = _account(conn, adapter)
        if row is None or _tag(row) != account_tag:
            raise ValueError("current cabinet not confirmed")
        policy = _policy(conn, row)
        version = int(policy["version"]) if policy is not None else 0
        if version != expected_version:
            raise ValueError("stale policy version")
        if policy is not None and (policy["mode"], policy["threshold_minor"]) == (mode, threshold_minor):
            funding._actor(actor_id)
            balance._reauthorize(actor_id, adapter)
            return _public(policy, row, _open(conn, row, version))
        funding._actor(actor_id)
        balance._reauthorize(actor_id, adapter)
        conn.execute("""INSERT INTO growth_funding_warning_policy(account_digest,provider_account_id,version,mode,
            threshold_minor,changed_by,changed_at) VALUES(?,?,?,?,?,?,?)""",
            (*_key(row), version+1, mode, threshold_minor, actor_id, now.isoformat()))
        # Policy change is not recovery; never relabel the old episode as
        # financially resolved merely because the owner changed a threshold.
        conn.execute("""UPDATE growth_funding_warning_evidence SET closed_at=?,close_reason='POLICY_CHANGED',resolution_digest=?
            WHERE account_digest=? AND provider_account_id=? AND policy_version=? AND closed_at IS NULL""",
            (now.isoformat(), _digest([_key(row), version+1, mode, threshold_minor]), *_key(row), version))
    return read_warning_policy(actor_id)


def record_verified_forecast(actor_id: int, *, evidence: dict[str, Any], forecast: dict[str, Any],
                             expected_monitor: str | None = None) -> str:
    """Evaluate one exact fresh provider observation; enqueue only via typed outbox."""
    adapter = _current_adapter(actor_id)
    if not isinstance(evidence, dict) or not isinstance(forecast, dict):
        return "UNVERIFIED"
    snapshot = evidence.get("balance")
    account = evidence.get("account_digest")
    observation = evidence.get("observation_digest")
    if (adapter is None or evidence.get("reason") is not None or forecast.get("state") != "SCENARIO"
            or not isinstance(snapshot, dict) or snapshot.get("state") != "OBSERVED" or snapshot.get("currency") != "RUB"
            or account != balance._digest(adapter.account) or not isinstance(observation, str) or not _HEX.fullmatch(observation)):
        return "UNVERIFIED"
    try:
        observed = datetime.fromisoformat(snapshot["observed_at"])
        as_of = datetime.fromisoformat(evidence["as_of"])
        amount, rate = snapshot["amount_minor"], forecast["daily_rate_minor"]
        hours, recommended = forecast["depletion_hours"], forecast["recommended_topup_minor"]
    except (KeyError, TypeError, ValueError):
        return "UNVERIFIED"
    now = balance._now()
    if (not funding._utc(observed) or not funding._utc(as_of) or not observed <= as_of <= now <= observed+timedelta(seconds=120)
            or observed.astimezone(balance.ZoneInfo("Europe/Moscow")).date() != now.astimezone(balance.ZoneInfo("Europe/Moscow")).date()
            or type(amount) is not int or type(rate) is not int or rate <= 0
            or type(hours) is not int or not 0 <= hours < 2**63 or type(recommended) is not int or not 0 <= recommended < 2**63):
        return "UNVERIFIED"
    # The canonical forecast must reproduce from its exact daily matrix,
    # commitments, date and balance; do not accept caller-provided estimates.
    from services.growth_autopilot_core import direct_depletion_forecast
    daily = evidence.get("daily_spend_minor")
    until = evidence.get("until")
    weekly = evidence.get("weekly_commitments_minor")
    expected_until = observed.astimezone(balance.ZoneInfo("Europe/Moscow")).date() - timedelta(days=1)
    if (type(until) is not date or until != expected_until or not isinstance(daily, dict)
            or set(daily) != {until-timedelta(days=i) for i in range(30)}
            or any(type(n) is not int or not 0 <= n < 2**63 for n in daily.values())
            or type(weekly) is not int or not 0 < weekly < 2**63):
        return "UNVERIFIED"
    derived = direct_depletion_forecast(balance_minor=amount, daily_spend_minor=daily,
                    weekly_commitments_minor=weekly, until=until)
    if derived != forecast:
        return "UNVERIFIED"
    digest = _digest([account, observation, evidence["as_of"], sorted(daily.items()),
                      weekly, str(until), forecast])
    try:
        with db() as conn, tx(conn):
            balance._observation_lock(conn, now)
            row = _account(conn, adapter)
            if (row is None or row["account_digest"] != account or row["evidence_digest"] != observation
                    or balance._public(row, fresh=True) != snapshot):
                return "UNVERIFIED"
            policy = _policy(conn, row)
            if policy is None or policy["mode"] != "recommend":
                return "MANUAL"
            if expected_monitor is not None and _monitor_binding(conn, adapter) != (actor_id, expected_monitor):
                return "UNVERIFIED"
            # Check authority and freshness once more immediately before
            # mutating local warning evidence, even after lock contention.
            funding._actor(actor_id)
            balance._reauthorize(actor_id, adapter)
            now = balance._now()
            if (not observed <= as_of <= now <= observed+timedelta(seconds=120)
                    or observed.astimezone(balance.ZoneInfo("Europe/Moscow")).date() != now.astimezone(balance.ZoneInfo("Europe/Moscow")).date()):
                return "UNVERIFIED"
            low = policy["threshold_minor"] is not None and amount <= policy["threshold_minor"]
            depletion = hours <= 24
            version = int(policy["version"])
            active = _open(conn, row, version)
            if not (low or depletion):
                if active is not None:
                    conn.execute("""UPDATE growth_funding_warning_evidence SET closed_at=?,close_reason='RECOVERED',resolution_digest=?
                        WHERE warning_id=? AND closed_at IS NULL""", (now.isoformat(), digest, active["warning_id"]))
                return "NOT_TRIGGERED"
            if active is not None:
                return "ALREADY_RECORDED"
            reason = "LOW_BALANCE_AND_DEPLETION" if low and depletion else "LOW_BALANCE" if low else "DEPLETION"
            recommendation = max(recommended, max(0, policy["threshold_minor"]-amount) if low else 0)
            if recommendation >= 2**63:
                return "UNVERIFIED"
            from services.growth_funding_notification_preference import warning_notification_metadata
            notification_state, notification_version = warning_notification_metadata(conn, row, actor_id)
            warning_id = str(uuid4())
            conn.execute("""INSERT INTO growth_funding_warning_evidence(warning_id,account_digest,provider_account_id,
                policy_version,actor_id,observed_at,as_of,observation_digest,forecast_digest,reason,balance_minor,
                daily_rate_minor,depletion_hours,recommended_minor,notification_state,notification_version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (warning_id, *_key(row), version, actor_id, snapshot["observed_at"], evidence["as_of"],
                 observation, digest, reason, amount, rate, hours, recommendation, notification_state, notification_version))
            from services.messenger.funding_warning_delivery import enqueue_locked
            enqueue_locked(conn, actor_id, warning_id)
            return "RECORDED"
    except (sqlite3.Error, OSError):
        return "UNAVAILABLE"



_MONITOR_KEY = "growth_funding_monitor_v1"


def monitor_enabled() -> bool:
    from services.messenger.funding_warning_delivery import enabled
    return os.getenv("GROWTH_FUNDING_MONITOR_ENABLED", "").strip() == "1" and enabled()


def _monitor_binding(conn: Any, adapter: Any) -> tuple[int, str] | None:
    """Exact consent and current sealed account identity; no provider call."""
    from services import growth_funding_notification_preference as preference
    if not monitor_enabled():
        return None
    row = _account(conn, adapter)
    if row is None:
        return None
    policy, consent = _policy(conn, row), preference._consent(conn, row)
    if policy is None or policy["mode"] != "recommend" or consent is None or not consent["enabled"]:
        return None
    actor = int(consent["actor_id"])
    if int(policy["changed_by"]) != actor or preference._recipient_binding(conn, actor, consent["platform"]) != consent["recipient_digest"]:
        return None
    funding._actor(actor)
    identity = balance.read_direct_account_identity(actor, adapter.account, conn=conn)
    if identity["state"] not in {"RECENT_ACCOUNT_IDENTITY", "HISTORICAL_ACCOUNT_IDENTITY"} or identity["account_currency"] != "RUB":
        return None
    return actor, _digest([_key(row), identity["identity_digest"], actor, policy["version"],
                           consent["version"], consent["recipient_digest"]])


def _authorize_monitor(actor: int, binding: str) -> None:
    adapter = _current_adapter(actor)
    with db() as conn:
        if _monitor_binding(conn, adapter) != (actor, binding):
            raise PermissionError("funding_monitor_authorization_changed")


def run_scheduled_funding_warning() -> str:
    """One durable, consent-authorized read claim per UTC hour, no blind retry."""
    if not monitor_enabled():
        return "DISABLED"
    try:
        adapter = balance._adapter()
        now = balance._now()
        hour = int(now.timestamp()) // 3600 * 3600
        with db() as conn, tx(conn):
            balance._observation_lock(conn, now)
            current = _monitor_binding(conn, adapter)
            if current is None:
                return "NOT_AUTHORIZED"
            actor, binding = current
            initial = json.dumps({"binding": binding, "state": "STARTED"})
            claimed = conn.execute("""INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                WHERE engine_state.updated_at < excluded.updated_at""", (_MONITOR_KEY, initial, hour))
            if claimed.rowcount != 1:
                return "ALREADY_CHECKED"
    except (PermissionError, CampaignBlocked, ValueError):
        return "NOT_AUTHORIZED"
    except (sqlite3.Error, OSError):
        return "UNAVAILABLE"
    status = "UNVERIFIED"
    try:
        from services.growth_autopilot import build_provider_depletion_forecast
        _authorize_monitor(actor, binding)
        result = build_provider_depletion_forecast(staff_id=actor, expected_monitor=binding,
                    extra_authorize=lambda: _authorize_monitor(actor, binding))
        _authorize_monitor(actor, binding)
        if result["forecast"]["state"] == "SCENARIO" and result["warning"] in {"RECORDED", "ALREADY_RECORDED", "NOT_TRIGGERED"}:
            status = result["warning"]
    except (PermissionError, CampaignBlocked, ValueError):
        status = "UNVERIFIED"
    except (sqlite3.Error, OSError):
        status = "UNAVAILABLE"
    try:
        with db() as conn, tx(conn):
            conn.execute("UPDATE engine_state SET value=? WHERE key=? AND updated_at=? AND value=?",
                         (json.dumps({"binding": binding, "state": status}), _MONITOR_KEY, hour, initial))
    except (sqlite3.Error, OSError):
        return "UNAVAILABLE"
    return status


def funding_monitor_snapshot(actor: int) -> dict[str, Any]:
    """Owner-visible local status only; never probes or starts a check."""
    funding._actor(actor)
    result: dict[str, Any] = {"enabled": monitor_enabled(), "state": "DISABLED", "hour_utc": None}
    if not result["enabled"]:
        return result
    result["state"] = "NOT_AUTHORIZED"
    try:
        adapter = _current_adapter(actor)
        with db() as conn:
            current = _monitor_binding(conn, adapter)
            if current is None or current[0] != actor:
                return result
            row = conn.execute("SELECT value,updated_at FROM engine_state WHERE key=?", (_MONITOR_KEY,)).fetchone()
        result["state"] = "AWAITING_CHECK"
        if row is not None:
            data = json.loads(row["value"])
            if (not isinstance(data, dict) or type(row["updated_at"]) is not int
                    or not 0 <= row["updated_at"] <= int(balance._now().timestamp())):
                result["state"] = "UNAVAILABLE"
            elif data.get("binding") == current[1] and data.get("state") in {"STARTED", "UNVERIFIED", "UNAVAILABLE", "RECORDED", "ALREADY_RECORDED", "NOT_TRIGGERED"}:
                result["state"] = data["state"]
                result["hour_utc"] = datetime.fromtimestamp(row["updated_at"], balance.timezone.utc).isoformat()
        _authorize_monitor(actor, current[1])
        return result
    except (PermissionError, CampaignBlocked):
        return {"enabled": monitor_enabled(), "state": "NOT_AUTHORIZED", "hour_utc": None}
    except (ValueError, TypeError):
        return {"enabled": monitor_enabled(), "state": "UNAVAILABLE", "hour_utc": None}
    except (sqlite3.Error, OSError):
        return {"enabled": monitor_enabled(), "state": "UNAVAILABLE", "hour_utc": None}
