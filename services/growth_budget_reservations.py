"""One guarded admission receipt for commercial spend, not a financial ledger.

An immutable envelope is reserved immediately before the existing provider
execution. The execution owner, not a second status machine, determines when
that envelope is unresolved. Unknown and crashed attempts never time out into
available headroom. There is deliberately no synthetic quote for visual/VK.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from services.db import db, tx
from services.migrations._helpers import table_exists

_LOCK_KEY = "growth_budget_admission_lock_v1"
_ACTIONS = frozenset({"campaign_launch", "campaign_resume", "budget_change"})
_HEX64 = re.compile(r"[a-f0-9]{64}")


class BudgetAdmissionBlocked(RuntimeError):
    """No provider call permitted; public message contains no credentials."""


@dataclass(frozen=True)
class SpendEnvelope:
    provider: str
    account_digest: str
    scope: str
    observed_day: str
    observed_at: datetime
    month_spent_minor: int
    day_spent_minor: int | None
    month_required_minor: int
    day_required_minor: int | None
    weekly_gross_minor: int
    month_cap_minor: int
    day_cap_minor: int | None
    provider_evidence_digest: str
    policy_version: int | None = None
    week_start: str | None = None
    week_spent_minor: int | None = None
    week_commitments_minor: int | None = None
    week_required_minor: int | None = None
    week_evidence_digest: str | None = None


@dataclass(frozen=True)
class GrowthBudgetPolicy:
    weekly_limit_minor: int
    monthly_limit_minor: int | None
    currency: str
    timezone: str
    automatic_reallocation: bool
    automatic_budget_increase: bool
    emergency_stop: bool
    version: int
    daily_limit_minor: int | None = None


def week_start(now: datetime) -> str:
    local = now.astimezone(ZoneInfo("Europe/Moscow")).date()
    return (local - timedelta(days=local.weekday())).isoformat()


def _limits(conn: Any) -> dict[str, int]:
    if not table_exists(conn, "growth_budget_limits"):
        if global_budget_required():
            raise BudgetAdmissionBlocked("Не применена миграция раздельных лимитов.")
        return {}
    rows = conn.execute("SELECT selector,limit_minor FROM growth_budget_limits").fetchall()
    if any(not valid_limit_selector(row["selector"]) or type(row["limit_minor"]) is not int
           or not 0 < row["limit_minor"] <= 10**12 for row in rows):
        raise BudgetAdmissionBlocked("Не подтверждена конфигурация раздельных лимитов.")
    return {str(row["selector"]): int(row["limit_minor"]) for row in rows}


def valid_limit_selector(selector: Any) -> bool:
    return type(selector) is str and (selector in {"day", "month", "generation"}
        or re.fullmatch(r"provider:(yandex_direct|vk_ads|telegram_ads)", selector) is not None
        or re.fullmatch(r"campaign:yandex_direct:[a-f0-9]{64}:[1-9][0-9]{0,17}", selector) is not None
        or re.fullmatch(r"product:[a-z0-9][a-z0-9_-]{0,47}", selector) is not None)


def _merged_monthly(original: int | None, additional: int | None) -> int | None:
    values = [value for value in (original, additional) if value is not None]
    return min(values) if values else None


def _policy_in_conn(conn: Any) -> GrowthBudgetPolicy:
    if not table_exists(conn, "growth_budget_policy"):
        raise BudgetAdmissionBlocked("Не применена миграция недельной политики.")
    row = conn.execute("SELECT * FROM growth_budget_policy WHERE id=1").fetchone()
    if row is None:
        raise BudgetAdmissionBlocked("Недельный лимит не настроен.")
    limits = _limits(conn)
    return GrowthBudgetPolicy(int(row['weekly_limit_minor']), _merged_monthly(row['monthly_limit_minor'], limits.get('month')), str(row['currency']),
                              str(row['timezone']), bool(row['automatic_reallocation']), bool(row['automatic_budget_increase']),
                              bool(row['emergency_stop']), int(row['version']), limits.get('day'))


def current_budget_policy(*, connection_factory: Any = None) -> GrowthBudgetPolicy:
    try:
        with (connection_factory or db)() as conn:
            return _policy_in_conn(conn)
    except (sqlite3.Error, OSError) as exc:
        raise BudgetAdmissionBlocked("Недельная политика недоступна.") from exc


def assert_current_policy(version: int, *, connection_factory: Any = None) -> None:
    policy = current_budget_policy(connection_factory=connection_factory)
    if policy.version != version or policy.emergency_stop:
        raise BudgetAdmissionBlocked("Недельная политика изменилась или включена аварийная остановка.")


def record_weekly_observation(*, account: str, observed_at: datetime, confirmed_expenses_minor: int,
                              active_commitments_minor: int, digest: str, proposed_commitments_minor: int | None = None,
                              campaign_exposures_minor: dict[int, int] | None = None,
                              credential_digest: str | None = None, connection_factory: Any = None,
                              authorize_locked: Callable[[Any], None] | None = None) -> None:
    if (observed_at.tzinfo is None or observed_at.utcoffset() != timedelta(0)
            or not _HEX64.fullmatch(digest) or not account or
            (credential_digest is not None and (not isinstance(credential_digest, str) or not _HEX64.fullmatch(credential_digest))) or
            any(type(n) is not int or not 0 <= n < 2**63 for n in (confirmed_expenses_minor, active_commitments_minor))
            or (proposed_commitments_minor is not None and (type(proposed_commitments_minor) is not int or not 0 <= proposed_commitments_minor < 2**63))):
        raise BudgetAdmissionBlocked("Недельное наблюдение не подтверждено.")
    if campaign_exposures_minor is not None and (
            type(campaign_exposures_minor) is not dict
            or any(type(cid) is not int or cid <= 0 or type(value) is not int or not 0 <= value < 2**63
                   for cid, value in campaign_exposures_minor.items())
            or proposed_commitments_minor is None
            or sum(campaign_exposures_minor.values()) != confirmed_expenses_minor + proposed_commitments_minor):
        raise BudgetAdmissionBlocked("Не подтверждена разбивка резерва кампаний.")
    with (connection_factory or db)() as conn, tx(conn):
        _lock(conn, observed_at)
        _policy_in_conn(conn)
        if authorize_locked is not None:
            authorize_locked(conn)
        prior = conn.execute("SELECT account_digest,observed_at FROM growth_budget_weekly_observation WHERE id=1").fetchone()
        identity = account_digest(account)
        if prior is not None and prior['account_digest'] != identity:
            raise BudgetAdmissionBlocked("Не подтверждены обязательства предыдущего рекламного кабинета.")
        if prior is not None and str(prior['observed_at']) > observed_at.isoformat():
            raise BudgetAdmissionBlocked("Доступно более свежее наблюдение бюджета.")
        conn.execute("""INSERT INTO growth_budget_weekly_observation(id,account_digest,observed_at,week_start,
            confirmed_expenses_minor,active_commitments_minor,evidence_digest,proposed_commitments_minor,credential_digest)
            VALUES(1,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET observed_at=excluded.observed_at,week_start=excluded.week_start,
            confirmed_expenses_minor=excluded.confirmed_expenses_minor,active_commitments_minor=excluded.active_commitments_minor,
            evidence_digest=excluded.evidence_digest,proposed_commitments_minor=excluded.proposed_commitments_minor,
            credential_digest=excluded.credential_digest""", (identity, observed_at.isoformat(), week_start(observed_at),
            confirmed_expenses_minor, active_commitments_minor, digest, proposed_commitments_minor, credential_digest))
        if table_exists(conn, "growth_budget_scope_observation"):
            conn.execute("DELETE FROM growth_budget_scope_observation WHERE id=1")
            if campaign_exposures_minor is not None:
                conn.execute("INSERT INTO growth_budget_scope_observation VALUES(1,?,?,?,?)",
                             (identity, observed_at.isoformat(), digest,
                              json.dumps(campaign_exposures_minor, sort_keys=True, separators=(",", ":"))))



def change_budget_policy(*, expected_version: int, actor_id: int, weekly_limit_minor: int | None = None,
                         emergency_stop: bool | None = None) -> dict[str, Any]:
    if (type(expected_version) is not int or expected_version <= 0 or type(actor_id) is not int or actor_id <= 0
            or (weekly_limit_minor is not None and (type(weekly_limit_minor) is not int or not 0 < weekly_limit_minor <= 10**12))
            or (emergency_stop is not None and type(emergency_stop) is not bool)
            or (weekly_limit_minor is None and emergency_stop is None)):
        raise BudgetAdmissionBlocked("Некорректное изменение недельной политики.")
    from services.admin import is_platform_admin
    from services.growth_apply_gateway import require_campaign_operator

    if not is_platform_admin(actor_id):
        raise PermissionError("Нет права изменять общий рекламный бюджет.")
    require_campaign_operator(actor_id, "budget_change")
    now = datetime.now(timezone.utc)
    with db() as conn, tx(conn):
        _lock(conn, now)
        policy = _policy_in_conn(conn)
        if policy.version != expected_version:
            raise BudgetAdmissionBlocked("Недельный лимит уже изменился; откройте проверку заново.")
        weekly = weekly_limit_minor if weekly_limit_minor is not None else policy.weekly_limit_minor
        stopped = emergency_stop if emergency_stop is not None else policy.emergency_stop
        version = policy.version + 1
        if conn.execute("UPDATE growth_budget_policy SET weekly_limit_minor=?,emergency_stop=?,version=? WHERE id=1 AND version=?",
                        (weekly, int(stopped), version, expected_version)).rowcount != 1:
            raise BudgetAdmissionBlocked("Недельный лимит уже изменился.")
        conn.execute("INSERT INTO growth_budget_change_history VALUES(?,?,?,?,?)",
                     (version, weekly, int(stopped), actor_id, now.isoformat()))
    return read_budget_admin_snapshot()


def change_budget_limit(*, expected_version: int, actor_id: int, selector: str,
                        limit_minor: int | None) -> dict[str, Any]:
    """Set or explicitly remove a narrowing local limit; never authorizes spend."""
    if (type(expected_version) is not int or expected_version <= 0 or type(actor_id) is not int or actor_id <= 0
            or not valid_limit_selector(selector)
            or (limit_minor is not None and (type(limit_minor) is not int or not 0 < limit_minor <= 10**12))):
        raise BudgetAdmissionBlocked("Некорректный раздельный бюджет.")
    from services.admin import is_platform_admin
    from services.growth_apply_gateway import require_campaign_operator

    if not is_platform_admin(actor_id):
        raise PermissionError("Нет права изменять раздельный рекламный бюджет.")
    require_campaign_operator(actor_id, "budget_change")
    now = datetime.now(timezone.utc)
    with db() as conn, tx(conn):
        _lock(conn, now)
        policy = _policy_in_conn(conn)
        if policy.version != expected_version or not table_exists(conn, "growth_budget_limits"):
            raise BudgetAdmissionBlocked("Политика изменилась или миграция недоступна.")
        previous = _limits(conn).get(selector)
        if previous == limit_minor:
            raise BudgetAdmissionBlocked("Лимит уже в запрошенном состоянии.")
        version = policy.version + 1
        if conn.execute("UPDATE growth_budget_policy SET version=? WHERE id=1 AND version=?",
                        (version, expected_version)).rowcount != 1:
            raise BudgetAdmissionBlocked("Политика изменилась.")
        if limit_minor is None:
            conn.execute("DELETE FROM growth_budget_limits WHERE selector=?", (selector,))
        else:
            conn.execute("""INSERT INTO growth_budget_limits VALUES(?,?,?)
                ON CONFLICT(selector) DO UPDATE SET limit_minor=excluded.limit_minor,changed_version=excluded.changed_version""",
                (selector, limit_minor, version))
        conn.execute("INSERT INTO growth_budget_limits_history VALUES(?,?,?,?)",
                     (version, selector, previous, limit_minor))
        conn.execute("INSERT INTO growth_budget_change_history VALUES(?,?,?,?,?)",
                     (version, policy.weekly_limit_minor, int(policy.emergency_stop), actor_id, now.isoformat()))
    return read_budget_admin_snapshot()


def account_digest(account: str) -> str:
    return hashlib.sha256(account.encode("utf-8")).hexdigest()


def budget_credential_digest(account: str, token: str) -> str:
    """Domain-separated local evidence binding; never exposed in a report."""
    return hashlib.sha256(("metrotherapy:direct-budget-credential:v1\0" + account + "\0" + token).encode()).hexdigest()


def _current_budget_binding() -> tuple[str, str] | None:
    from services.growth_yandex_oauth import OAuthBlocked, load_yandex_oauth

    account = os.getenv("GROWTH_YANDEX_CLIENT_LOGIN", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", account):
        return None
    try:
        credential = load_yandex_oauth(refresh_if_expiring=False)
    except OAuthBlocked:
        return None
    if credential.pending_reason or not credential.read_allowed or "direct:api" not in credential.scopes:
        return None
    return account_digest(account), budget_credential_digest(account, credential.access_token)


def _observation_scope(row: Any, binding: tuple[str, str] | None, now: datetime) -> str:
    if binding is None:
        return "CURRENT_CREDENTIAL_UNAVAILABLE"
    if row["account_digest"] != binding[0]:
        return "ACCOUNT_CHANGED"
    stored = dict(row).get("credential_digest")
    if not stored:
        return "UNSEALED_HISTORICAL"
    if stored != binding[1]:
        return "CREDENTIAL_CHANGED"
    try:
        observed = datetime.fromisoformat(row["observed_at"])
    except (TypeError, ValueError):
        return "UNVERIFIED_TIME"
    if observed.tzinfo is None or observed.utcoffset() != timedelta(0) or not timedelta(0) <= now - observed <= timedelta(seconds=120):
        return "STALE_HISTORICAL"
    return "CURRENT_BINDING"


def evidence_digest(monthly: dict[int, int], daily: dict[int, int] | None,
                    limits: tuple[int, ...], *, requested_weekly_minor: int) -> str:
    data = {"monthly": sorted(monthly.items()), "daily": sorted(daily.items()) if daily is not None else None,
            "other_net_weekly_minor": sorted(limits), "requested_weekly_minor": requested_weekly_minor}
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def global_budget_configured() -> bool:
    return any(os.getenv(key, "").strip() for key in ("GROWTH_MONTHLY_BUDGET_MINOR", "GROWTH_DAILY_BUDGET_MINOR"))


def global_budget_required() -> bool:
    # Real operation in any runtime may never silently downgrade to the old
    # single-provider monitor. Only synthetic tests may exercise its legacy
    # path without claiming a global limit; real external calls are forbidden there.
    return (os.getenv("APP_ENV", "").strip().lower() != "test"
            or bool(os.getenv("GROWTH_EXECUTION_MODE", "").strip()))


def unverified_provider_sources() -> tuple[str, ...]:
    """Configured integrations with no confirmed full spend/cost envelope.

    A token or account configured even when its flag says off is not proof
    that the external account has no existing liabilities.
    """
    disabled = {"", "0", "false", "no", "off"}

    def configured(flags: tuple[str, ...], credentials: tuple[str, ...]) -> bool:
        return (any(os.getenv(name, "").strip().lower() not in disabled for name in flags)
                or any(os.getenv(name, "").strip() for name in credentials))

    result = []
    if configured(("GROWTH_VK_ADS_ENABLED", "GROWTH_VK_ADS_WRITES_ENABLED"),
                  ("GROWTH_VK_ADS_ACCESS_TOKEN", "GROWTH_VK_ADS_ACCOUNT_ID", "GROWTH_VK_ADS_OAUTH_TOKEN_FILE")):
        result.append("vk_ads")
    if configured(("VISUAL_CREATIVE_ENABLED",), ("VISUAL_GATEWAY_URL", "VISUAL_GATEWAY_TOKEN")):
        result.append("visual_gateway")
    if configured(("GROWTH_TELEGRAM_ADS_ENABLED", "GROWTH_TELEGRAM_ADS_WRITES_ENABLED"), ()):
        result.append("telegram_ads")
    return tuple(result)


def visual_budget_block_reason() -> str | None:
    if global_budget_configured():
        # No authoritative bounded cost/receipt is defined by the configured
        # visual gateway contract. Never infer one from duration/model/prices.
        return "visual_global_budget_reservation_unavailable"
    if global_budget_required():
        try:
            current_budget_policy()
        except BudgetAdmissionBlocked:
            return "visual_global_budget_not_configured"
        return "visual_global_budget_reservation_unavailable"
    return None


def _validate(envelope: SpendEnvelope, now: datetime) -> None:
    if (envelope.provider != "yandex_direct" or envelope.scope not in {"global", "direct_only"}
            or not _HEX64.fullmatch(envelope.account_digest) or not _HEX64.fullmatch(envelope.provider_evidence_digest)):
        raise BudgetAdmissionBlocked("Не подтверждён источник денежного резерва.")
    if (now.tzinfo is None or envelope.observed_at.tzinfo is None or now.utcoffset() != timedelta(0)
            or envelope.observed_at.utcoffset() != timedelta(0)
            or not timedelta(0) <= now - envelope.observed_at <= timedelta(seconds=120)
            or now.astimezone(ZoneInfo("Europe/Moscow")).date().isoformat() != envelope.observed_day):
        raise BudgetAdmissionBlocked("Данные денежного резерва устарели.")
    numbers = (envelope.month_spent_minor, envelope.month_required_minor, envelope.weekly_gross_minor,
               envelope.month_cap_minor)
    if (any(type(n) is not int or not 0 <= n < 2**63 for n in numbers)
            or envelope.month_cap_minor <= 0 or envelope.weekly_gross_minor <= 0
            or not envelope.month_spent_minor + envelope.weekly_gross_minor <= envelope.month_required_minor <= envelope.month_cap_minor):
        raise BudgetAdmissionBlocked("Не подтверждён допустимый месячный денежный резерв.")
    day = (envelope.day_spent_minor, envelope.day_required_minor, envelope.day_cap_minor)
    if envelope.scope == "global":
        spent, required, cap = day
        if type(spent) is not int or type(required) is not int or type(cap) is not int:
            raise BudgetAdmissionBlocked("Не подтверждён допустимый дневной денежный резерв.")
        if (not 0 <= spent < 2**63 or not 0 <= required < 2**63 or not 0 < cap < 2**63
                or not spent + (envelope.week_commitments_minor if envelope.week_commitments_minor is not None else envelope.weekly_gross_minor) <= required <= cap
                or spent > envelope.month_spent_minor):
            raise BudgetAdmissionBlocked("Не подтверждён допустимый дневной денежный резерв.")
    elif any(n is not None for n in day) or global_budget_required():
        raise BudgetAdmissionBlocked("Для коммерческого исполнения нужны общий дневной и месячный лимиты.")


def _lock(conn: Any, now: datetime) -> None:
    # A write to a single existing engine-state key serializes the following
    # read+insert on both SQLite and PostgreSQL. There is no separate lock lease
    # that could expire and allow two simultaneous provider writes.
    conn.execute(
        "INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (_LOCK_KEY, "locked", int(now.timestamp())),
    )


def _enforce_local_limits(conn: Any, envelope: SpendEnvelope, policy: GrowthBudgetPolicy) -> None:
    limits = _limits(conn)
    if policy.daily_limit_minor is not None and (envelope.day_required_minor is None
            or envelope.day_required_minor > policy.daily_limit_minor):
        raise BudgetAdmissionBlocked("Дневной локальный лимит исчерпан.")
    provider_cap = limits.get("provider:" + envelope.provider)
    if provider_cap is not None and (envelope.week_required_minor is None
            or envelope.week_required_minor > provider_cap):
        raise BudgetAdmissionBlocked("Недельный лимит рекламной площадки исчерпан.")
    if any(key.startswith("product:") for key in limits):
        raise BudgetAdmissionBlocked("Есть лимит продукта без подтверждённой привязки кампаний. Требуется сверка.")
    campaign_limits = {key: value for key, value in limits.items() if key.startswith("campaign:")}
    if not campaign_limits:
        return
    row = conn.execute("SELECT * FROM growth_budget_scope_observation WHERE id=1").fetchone()
    if (row is None or row["account_digest"] != envelope.account_digest
            or row["observed_at"] != envelope.observed_at.isoformat()
            or row["evidence_digest"] != envelope.week_evidence_digest):
        raise BudgetAdmissionBlocked("Не подтверждён резерв отдельных кампаний.")
    try:
        scopes = json.loads(row["campaign_exposures_json"])
        if (type(scopes) is not dict or any(type(value) is not int or value < 0 for value in scopes.values())
                or sum(scopes.values()) != envelope.week_required_minor):
            raise ValueError("invalid scope exposure")
    except (ValueError, TypeError):
        raise BudgetAdmissionBlocked("Не подтверждён резерв отдельных кампаний.") from None
    for selector, cap in campaign_limits.items():
        _, provider, account, campaign = selector.split(":")
        if provider != envelope.provider or account != envelope.account_digest or campaign not in scopes:
            raise BudgetAdmissionBlocked("Настроенная кампания отсутствует в полной сверке.")
        if scopes[campaign] > cap:
            raise BudgetAdmissionBlocked("Недельный лимит отдельной кампании исчерпан.")


def reserve_execution(*, request_id: int, target_key: str, envelope: SpendEnvelope, now: datetime,
                      connection_factory: Any = None) -> None:
    """Reserve one admitted total exposure; caller must own the live claim.

    The amount is not spent or charged. It is the conservative required
    account-wide envelope, so concurrent unknown envelopes must not be added
    or released by guessing which provider already includes them.
    """
    _validate(envelope, now)
    if type(request_id) is not int or request_id <= 0:
        raise BudgetAdmissionBlocked("Нет действующей заявки на расход.")
    with (connection_factory or db)() as conn, tx(conn):
        if not table_exists(conn, "growth_budget_reservations") or not table_exists(conn, "growth_apply_executions"):
            raise BudgetAdmissionBlocked("Не применена миграция денежного резерва.")
        _lock(conn, now)
        if envelope.policy_version is not None:
            policy = _policy_in_conn(conn)
            week_values = (envelope.week_spent_minor, envelope.week_commitments_minor, envelope.week_required_minor)
            if (policy.version != envelope.policy_version or policy.emergency_stop
                    or envelope.week_start != week_start(now) or any(type(n) is not int or not 0 <= n < 2**63 for n in week_values)
                    or envelope.week_spent_minor is None or envelope.week_commitments_minor is None or envelope.week_required_minor is None
                    or envelope.week_required_minor != envelope.week_spent_minor + envelope.week_commitments_minor
                    or envelope.week_required_minor > policy.weekly_limit_minor
                    or (policy.monthly_limit_minor is not None and envelope.month_required_minor > policy.monthly_limit_minor)):
                raise BudgetAdmissionBlocked("Недельный лимит исчерпан, устарел или аварийно остановлен.")
            observation = conn.execute("SELECT * FROM growth_budget_weekly_observation WHERE id=1").fetchone()
            if (observation is None or observation['account_digest'] != envelope.account_digest
                    or observation['observed_at'] != envelope.observed_at.isoformat()
                    or observation['week_start'] != envelope.week_start
                    or observation['confirmed_expenses_minor'] != envelope.week_spent_minor
                    or observation['proposed_commitments_minor'] != envelope.week_commitments_minor
                    or observation['evidence_digest'] != envelope.week_evidence_digest):
                raise BudgetAdmissionBlocked("Не подтверждено текущее недельное наблюдение.")
            _enforce_local_limits(conn, envelope, policy)
        elif global_budget_required():
            raise BudgetAdmissionBlocked("Нет проверенного недельного резерва.")
        owner = conn.execute(
             "SELECT r.target_platform,r.action_type,r.status AS request_status,e.target_key,e.status AS execution_status "
            "FROM growth_apply_requests r JOIN growth_apply_executions e ON r.id=e.request_id WHERE r.id=?",
            (request_id,),
        ).fetchone()
        if (owner is None or owner["target_platform"] != envelope.provider
                or owner["action_type"] not in _ACTIONS or owner["request_status"] != "approved"
                or owner["target_key"] != target_key or owner["execution_status"] != "claimed"
                or not target_key.startswith("yandex_direct:") or ":" not in target_key[14:]
                or account_digest(target_key[14:].rsplit(":", 1)[0]) != envelope.account_digest):
            raise BudgetAdmissionBlocked("Заявка не владеет денежным резервом.")
        # No rollover/timeout releases uncertain obligations. A previously
        # blocked or verified operation remains auditable but not reserved;
        # its confirmed current exposure must come from the next full report.
        outstanding = conn.execute(
            "SELECT b.request_id FROM growth_budget_reservations b JOIN growth_apply_executions e ON e.request_id=b.request_id "
            "WHERE e.status IN ('claimed','unknown') LIMIT 1"
        ).fetchone()
        if outstanding is not None:
            raise BudgetAdmissionBlocked("Есть неподтверждённый денежный резерв. Сначала завершите сверку.")
        inserted = conn.execute(
            """INSERT INTO growth_budget_reservations(
                   request_id,provider,account_digest,scope,observed_day,observed_at,reserved_at,
                   month_spent_minor,day_spent_minor,month_required_minor,day_required_minor,
                   weekly_gross_minor,month_cap_minor,day_cap_minor,provider_evidence_digest)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(request_id) DO NOTHING""",
            (request_id, envelope.provider, envelope.account_digest, envelope.scope, envelope.observed_day,
             envelope.observed_at.isoformat(), now.isoformat(), envelope.month_spent_minor, envelope.day_spent_minor,
             envelope.month_required_minor, envelope.day_required_minor, envelope.weekly_gross_minor,
             envelope.month_cap_minor, envelope.day_cap_minor, envelope.provider_evidence_digest),
        )
        if inserted.rowcount != 1:
            raise BudgetAdmissionBlocked("Денежный резерв этой заявки уже существует. Повтора не будет.")
        if envelope.policy_version is not None:
            conn.execute("UPDATE growth_budget_reservations SET policy_version=?,week_start=?,week_spent_minor=?,"
                         "week_commitments_minor=?,week_required_minor=?,week_evidence_digest=? WHERE request_id=?",
                         (envelope.policy_version, envelope.week_start, envelope.week_spent_minor,
                          envelope.week_commitments_minor, envelope.week_required_minor, envelope.week_evidence_digest, request_id))


def _read_cap(name: str) -> int | None:
    value = os.getenv(name, "").strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 18:
        return None
    parsed = int(value)
    return parsed if parsed > 0 else None


def budget_snapshot() -> dict[str, Any]:
    """Local read-only audit; a past report is never current spend proof."""
    result: dict[str, Any] = {
        "available": False, "global_month_cap_minor": _read_cap("GROWTH_MONTHLY_BUDGET_MINOR"),
        "global_day_cap_minor": _read_cap("GROWTH_DAILY_BUDGET_MINOR"), "active_reservations": None,
        "pending_without_reservation": None,
        "latest_observation": None, "visual_budget_block_reason": visual_budget_block_reason(),
        "external_spend_verified_now": False, "unverified_provider_sources": unverified_provider_sources(),
    }
    try:
        with db() as conn:
            if not table_exists(conn, "growth_budget_reservations") or not table_exists(conn, "growth_apply_executions"):
                return result
            count = conn.execute(
                "SELECT COUNT(*) FROM growth_budget_reservations b JOIN growth_apply_executions e ON e.request_id=b.request_id "
                "WHERE e.status IN ('claimed','unknown')"
            ).fetchone()
            unreserved = conn.execute(
                "SELECT COUNT(*) FROM growth_apply_executions e JOIN growth_apply_requests r ON r.id=e.request_id "
                "LEFT JOIN growth_budget_reservations b ON b.request_id=e.request_id "
                "WHERE e.status IN ('claimed','unknown') AND b.request_id IS NULL "
                "AND r.action_type IN ('campaign_launch','campaign_resume','budget_change')"
            ).fetchone()
            row = conn.execute(
                "SELECT b.request_id,b.provider,b.scope,b.observed_day,b.observed_at,"
                "b.month_spent_minor,b.day_spent_minor,b.month_required_minor,b.day_required_minor,"
                "b.month_cap_minor,b.day_cap_minor,e.status FROM growth_budget_reservations b "
                "JOIN growth_apply_executions e ON e.request_id=b.request_id ORDER BY b.reserved_at DESC,b.request_id DESC LIMIT 1"
            ).fetchone()
            result.update(available=True, active_reservations=int(count[0]), pending_without_reservation=int(unreserved[0]),
                          latest_observation=dict(row) if row is not None else None)
    except (sqlite3.Error, OSError):
        return result
    return result


def format_budget_snapshot(snapshot: dict[str, Any]) -> str:
    def shown(value: Any) -> str:
        return str(value) if type(value) is int else "не подтверждено"

    lines = ["💳 Общий денежный резерв (копейки, RUB)",
             f"Лимит: месяц {shown(snapshot.get('global_month_cap_minor'))}; день {shown(snapshot.get('global_day_cap_minor'))}.",
             f"Неподтверждённые операции с резервом: {shown(snapshot.get('active_reservations'))}.",
             f"Заявки изменения без подтверждённого резерва: {shown(snapshot.get('pending_without_reservation'))}.",
             "Локальный резерв не является оплатой или мгновенным ограничением кабинета."]
    row = snapshot.get("latest_observation")
    if row:
        lines.extend([f"Последняя проверка {row['observed_at']}; заявка #{row['request_id']} — {row['status']}.",
                      f"Сведения кабинета на тот момент: месяц {shown(row['month_spent_minor'])}; день {shown(row['day_spent_minor'])}.",
                      f"Требуемый резерв на тот момент: месяц {shown(row['month_required_minor'])}; день {shown(row['day_required_minor'])}."])
    else:
        lines.append("Подтверждённой проверенной заявки с резервом пока нет.")
    unknown = snapshot.get("unverified_provider_sources") or ()
    if unknown:
        lines.append("Неподтверждённые обязательства: " + ", ".join(unknown) + ".")
    if snapshot.get("visual_budget_block_reason"):
        lines.append("Платная генерация/рендер: заблокированы до подтверждённого общего лимита и стоимости операции.")
    lines.append("Актуальные расходы всех подключённых провайдеров не подтверждены этим локальным отчётом.")
    return "\n".join(lines)



_OBSERVATION_SCOPE_LABELS = {
    "NO_OBSERVATION": "проверенная сверка за текущую неделю отсутствует",
    "CURRENT_CREDENTIAL_UNAVAILABLE": "текущий кабинет или авторизация не подтверждены",
    "ACCOUNT_CHANGED": "кабинет изменился, сведения относятся к предыдущему кабинету",
    "UNSEALED_HISTORICAL": "историческая сверка не привязана к текущей авторизации",
    "CREDENTIAL_CHANGED": "авторизация кабинета изменилась, требуется свежая сверка",
    "UNVERIFIED_TIME": "время сверки не подтверждено",
    "STALE_HISTORICAL": "историческая сверка устарела, требуется свежая",
    "CURRENT_BINDING": "сверка привязана к текущему кабинету и авторизации",
}


def budget_observation_scope_label(scope: object) -> str:
    return _OBSERVATION_SCOPE_LABELS.get(str(scope), "достоверность сверки не подтверждена")


def budget_thresholds(snapshot: dict[str, Any]) -> dict[str, int | None]:
    """80/90/100% are observation bands, never automated spend controls."""
    result: dict[str, int | None] = {"spent_percent": None, "allocated_percent": None,
                                    "spent_band": None, "allocated_band": None}
    policy = snapshot.get("policy")
    if (snapshot.get("available") is not True or snapshot.get("observation_scope") != "CURRENT_BINDING"
            or snapshot.get("unverified_provider_sources") or not isinstance(policy, dict)):
        return result
    limit, spent, committed = policy.get("weekly_limit_minor"), snapshot.get("confirmed_expenses_minor"), snapshot.get("active_commitments_minor")
    if type(limit) is not int or limit <= 0 or any(type(n) is not int or n < 0 for n in (spent, committed)):
        return result
    for label, amount in (("spent", spent), ("allocated", spent + committed)):
        result[label+"_percent"] = 100 * amount // limit
        result[label+"_band"] = next((band for band in (100, 90, 80) if amount * 100 >= band * limit), 0)
    return result


def format_budget_thresholds(thresholds: dict[str, Any]) -> str:
    spent, allocated = thresholds.get("spent_percent"), thresholds.get("allocated_percent")
    if type(spent) is not int or type(allocated) is not int:
        return "Пороги 80/90/100%: совокупные расходы или обязательства не подтверждены."
    return (f"По последней точной сверке: расходы {spent}%, расходы и обязательства {allocated}% от недельного лимита. "
            "Пороги 80/90/100% — локальная диагностика, не автоматическая остановка.")

def read_budget_admin_snapshot() -> dict[str, Any]:
    result = budget_snapshot()
    result.update(policy=None, confirmed_expenses_minor=None, active_commitments_minor=None,
                  pending_reservations_minor=None, available_minor=None, needs_reduction=None, history=[],
                  observation_at=None, week_start=None, observation_scope="NO_OBSERVATION", local_limits={}, local_limits_history=[])
    now = datetime.now(timezone.utc)
    binding = _current_budget_binding()
    try:
        with db() as conn:
            policy = _policy_in_conn(conn)
            result['policy'] = asdict(policy)
            result["local_limits"] = _limits(conn)
            if table_exists(conn, "growth_budget_limits_history"):
                result["local_limits_history"] = [dict(r) for r in conn.execute(
                    "SELECT * FROM growth_budget_limits_history ORDER BY version DESC LIMIT 50").fetchall()]

            result['history'] = [dict(r) for r in conn.execute("SELECT * FROM growth_budget_change_history ORDER BY version DESC LIMIT 50").fetchall()]
            row = conn.execute("SELECT * FROM growth_budget_weekly_observation WHERE id=1").fetchone()
            latest = conn.execute("SELECT MAX(b.reserved_at) FROM growth_budget_reservations b JOIN growth_apply_executions e ON b.request_id=e.request_id WHERE e.status IN ('verified','unknown')").fetchone()
            outstanding = conn.execute("SELECT b.week_required_minor FROM growth_budget_reservations b JOIN growth_apply_executions e ON b.request_id=e.request_id WHERE e.status IN ('claimed','unknown')").fetchall()
            unresolved = bool(outstanding) or bool(result['pending_without_reservation'])
            if not unresolved:
                result['pending_reservations_minor'] = 0
            elif outstanding and all(r[0] is not None for r in outstanding):
                # Conservative admitted exposure is already a total; never add
                # again to historical expenses/commitments as if incremental.
                result['pending_reservations_minor'] = max(int(r[0]) for r in outstanding)
                if result['pending_reservations_minor'] > policy.weekly_limit_minor:
                    result['needs_reduction'] = True
            if row and row['week_start'] == week_start(now):
                result.update(confirmed_expenses_minor=int(row['confirmed_expenses_minor']),
                              active_commitments_minor=int(row['active_commitments_minor']),
                              observation_at=str(row['observed_at']), week_start=row['week_start'])
                result["observation_scope"] = _observation_scope(row, binding, now)
                exposure = result['confirmed_expenses_minor'] + result['active_commitments_minor']
                result['needs_reduction'] = max(exposure, result['pending_reservations_minor'] or 0) > policy.weekly_limit_minor
                # Last read is not proof of present external state. An unresolved
                # operation or other configured provider makes availability unknown.
                if (not unresolved and not result['unverified_provider_sources'] and not policy.emergency_stop
                        and not any(key != 'generation' for key in result['local_limits'])
                        and (not latest[0] or str(latest[0]) < str(row['observed_at']))
                        and result["observation_scope"] == "CURRENT_BINDING"):
                    result['available_minor'] = max(0, policy.weekly_limit_minor - exposure)
            result['available'] = True
        if result["observation_scope"] == "CURRENT_BINDING" and binding != _current_budget_binding():
            result["observation_scope"] = "CREDENTIAL_CHANGED"
            result["available_minor"] = None
    except (BudgetAdmissionBlocked, sqlite3.Error, OSError):
        result['available'] = False
    result["thresholds"] = budget_thresholds(result)
    return result
