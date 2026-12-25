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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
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


def account_digest(account: str) -> str:
    return hashlib.sha256(account.encode("utf-8")).hexdigest()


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
                  ("GROWTH_VK_ADS_ACCESS_TOKEN", "GROWTH_VK_ADS_ACCOUNT_ID")):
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
        return "visual_global_budget_not_configured"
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
                or not spent + envelope.weekly_gross_minor <= required <= cap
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
