"""Consent-bound weekly budget alerts over the canonical spending observation.

This owner records evidence, not a financial action or a second queue. The
existing messenger warning transport owns its only attempted delivery.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from typing import Any
from uuid import uuid4

from core.candidate_access import exclusive_candidate_enabled
from services import growth_budget_reservations as budget
from services import growth_funding_notification_preference as recipient
from services import growth_funding_requests as funding
from services import growth_funding_warnings as warnings
from services import growth_yandex_balance as balance
from services.db import db, tx
from services.growth_yandex_campaigns import CampaignUnconfirmed
from services.migrations._helpers import table_exists

_PREFERENCE = "growth_budget_notification_preference"
_MONITOR_KEY = "growth_budget_warning_monitor_v1"
_HEX = re.compile(r"[a-f0-9]{64}")


def delivery_enabled() -> bool:
    return not exclusive_candidate_enabled() and os.getenv("GROWTH_BUDGET_WARNING_DELIVERY_ENABLED", "").strip() == "1"


def monitor_enabled() -> bool:
    return delivery_enabled() and os.getenv("GROWTH_BUDGET_WARNING_MONITOR_ENABLED", "").strip() == "1"


def _account(conn: Any, adapter: Any) -> Any:
    return warnings._account(conn, adapter) if table_exists(conn, _PREFERENCE) else None


def _consent(conn: Any, account: Any) -> Any:
    if account is None:
        return None
    return conn.execute("""SELECT * FROM growth_budget_notification_preference
        WHERE account_digest=? AND provider_account_id=? ORDER BY version DESC LIMIT 1""", warnings._key(account)).fetchone()


def _credential(adapter: Any) -> str:
    return budget.budget_credential_digest(adapter.account, adapter.token)


def _identity(conn: Any, account: Any, actor: int, adapter: Any, now: datetime, *, fresh: bool = False) -> str | None:
    if account is None or adapter is None:
        return None
    identity = balance.read_direct_account_identity(actor, adapter.account, conn=conn, now=now)
    permitted = {"RECENT_ACCOUNT_IDENTITY"} if fresh else {"RECENT_ACCOUNT_IDENTITY", "HISTORICAL_ACCOUNT_IDENTITY"}
    return identity["identity_digest"] if identity["state"] in permitted and identity["account_currency"] == "RUB" else None


def _public(conn: Any, account: Any, actor: int, adapter: Any) -> dict[str, Any]:
    consent = _consent(conn, account)
    own = consent is not None and int(consent["actor_id"]) == actor
    other = bool(consent is not None and consent["enabled"] and not own)
    active = bool(own and consent["enabled"] and _identity(conn, account, actor, adapter, balance._now()) == consent["identity_digest"]
                  and _credential(adapter) == consent["credential_digest"]
                  and recipient._recipient_binding(conn, actor, consent["platform"]) == consent["recipient_digest"])
    recent = []
    if own:
        recent = [dict(row) for row in conn.execute("""SELECT week_start,metric,band,observed_at,dispatch_state
             FROM growth_budget_warning_evidence WHERE account_digest=? AND provider_account_id=? AND actor_id=?
             ORDER BY observed_at DESC,warning_id LIMIT 6""", (*warnings._key(account), actor)).fetchall()]
    return {"available": account is not None and not other, "account_tag": warnings._tag(account) if account is not None and not other else None,
            "version": int(consent["version"]) if consent is not None and not other else 0,
            "opt_in": active, "consent_saved": bool(own and consent["enabled"]), "platform": consent["platform"] if active else None,
            "delivery_enabled": delivery_enabled(), "monitor_enabled": monitor_enabled(), "warnings": recent}


def read_preference(actor: int) -> dict[str, Any]:
    adapter = warnings._current_adapter(actor)
    with db() as conn:
        result = _public(conn, _account(conn, adapter), actor, adapter)
    funding._actor(actor)
    if adapter is not None:
        balance._reauthorize(actor, adapter)
    return result


def change_preference(actor: int, *, enabled: bool, expected_version: int, account_tag: str,
                      platform: str, private_recipient: str, source_id: str) -> dict[str, Any]:
    if (type(enabled) is not bool or type(expected_version) is not int or expected_version < 0
            or not isinstance(account_tag, str) or not re.fullmatch(r"[a-f0-9]{24}", account_tag)
            or platform not in recipient._PLATFORMS or not isinstance(private_recipient, str)
            or not recipient._EXTERNAL.fullmatch(private_recipient) or not isinstance(source_id, str)
            or not recipient._SOURCE.fullmatch(source_id)):
        raise ValueError("invalid budget notification consent")
    adapter = warnings._current_adapter(actor)
    now = balance._now()
    with db() as conn, tx(conn):
        balance._observation_lock(conn, now)
        account = _account(conn, adapter)
        if account is None or warnings._tag(account) != account_tag:
            raise ValueError("budget cabinet not confirmed")
        old = _consent(conn, account)
        version = int(old["version"]) if old is not None else 0
        if version != expected_version:
            raise ValueError("stale budget consent")
        if old is not None and old["enabled"] and int(old["actor_id"]) != actor:
            raise PermissionError("budget recipient belongs to another owner")
        binding = recipient._recipient_binding(conn, actor, platform, private_recipient)
        identity = _identity(conn, account, actor, adapter, now)
        if binding is None or (enabled and identity is None):
            raise PermissionError("budget recipient or cabinet not verified")
        funding._actor(actor)
        balance._reauthorize(actor, adapter)
        if (not enabled and (old is None or not old["enabled"])) or (enabled and old is not None and old["enabled"]
                and old["platform"] == platform and old["recipient_digest"] == binding
                and old["credential_digest"] == _credential(adapter) and old["identity_digest"] == identity):
            return _public(conn, account, actor, adapter)
        if recipient._recipient_binding(conn, actor, platform, private_recipient) != binding:
            raise PermissionError("budget recipient changed")
        conn.execute("""INSERT INTO growth_budget_notification_preference(account_digest,provider_account_id,version,actor_id,
            enabled,platform,recipient_digest,credential_digest,identity_digest,source_digest,changed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (*warnings._key(account), version+1, actor, int(enabled), platform if enabled else None, binding if enabled else None,
             _credential(adapter), identity if identity is not None else old["identity_digest"], warnings._digest([platform, source_id]), now.isoformat()))
    return read_preference(actor)


def format_preference(view: dict[str, Any]) -> str:
    lines = ["Предупреждения недельного рекламного бюджета (80/90/100%): отдельное согласие, не уведомления о балансе.",
             "Расходы и расходы с обязательствами считаются отдельно. Повтор того же порога за неделю и версию политики не отправляется.",
             "Согласие разрешает почасовую проверку кабинета Директа, расходов и обязательств через API только при включённом режиме.",
             "Согласие: " + ("активно, личный чат " + view["platform"] if view["opt_in"] else "не активно или получатель не подтверждён") + ".",
             "Доставка: " + ("разрешена одна попытка" if view["delivery_enabled"] else "выключена") + "; автоматическая проверка: " +
             ("включена" if view["monitor_enabled"] else "выключена") + ". Расходы и лимиты не изменяются."]
    if view["available"]:
        lines.append(f"/adfunding budget-notify on|off {view['version']} {view['account_tag']}")
    outcomes = {"QUEUED": "ожидает попытки", "ATTEMPTING": "попытка начата", "ACCEPTED": "принято площадкой, прочтение не подтверждено",
                "UNKNOWN": "неоднозначный ответ, без повторной попытки", "BLOCKED": "отправка заблокирована", "NOT_ENQUEUED": "не в очереди"}
    for row in view["warnings"]:
        lines.append(f"{row['week_start']} · {'расходы' if row['metric']=='spent' else 'расходы с обязательствами'} ≥{row['band']}%: {outcomes.get(row['dispatch_state'], 'не подтверждено')}.")
    return "\n".join(lines)


def _unresolved(conn: Any) -> bool:
    return conn.execute("SELECT 1 FROM growth_apply_executions WHERE status IN ('claimed','unknown') LIMIT 1").fetchone() is not None


def _monitor_binding(conn: Any, adapter: Any, *, fresh_identity: bool = False) -> tuple[Any, Any, Any, str] | None:
    if not monitor_enabled() or budget.unverified_provider_sources() or _unresolved(conn):
        return None
    account = _account(conn, adapter)
    consent = _consent(conn, account)
    if consent is None or not consent["enabled"]:
        return None
    actor = int(consent["actor_id"])
    funding._actor(actor)
    balance._reauthorize(actor, adapter)
    now = balance._now()
    identity = _identity(conn, account, actor, adapter, now, fresh=fresh_identity)
    if (identity is None or identity != consent["identity_digest"] or _credential(adapter) != consent["credential_digest"]
            or recipient._recipient_binding(conn, actor, consent["platform"]) != consent["recipient_digest"]):
        return None
    policy = budget._policy_in_conn(conn)
    if policy.currency != "RUB" or policy.timezone != "Europe/Moscow" or policy.weekly_limit_minor <= 0:
        return None
    key = warnings._digest([warnings._key(account), actor, consent["version"], identity, _credential(adapter),
                            consent["recipient_digest"], policy.version, budget.week_start(now)])
    return account, consent, policy, key


def _observation(conn: Any, adapter: Any, policy: Any, now: datetime) -> Any:
    row = conn.execute("SELECT * FROM growth_budget_weekly_observation WHERE id=1").fetchone()
    if (row is None or row["week_start"] != budget.week_start(now)
            or budget._observation_scope(row, (budget.account_digest(adapter.account), _credential(adapter)), now) != "CURRENT_BINDING"
            or not _HEX.fullmatch(str(row["evidence_digest"]))
            or any(type(row[key]) is not int or row[key] < 0 for key in ("confirmed_expenses_minor", "active_commitments_minor"))
            or conn.execute("SELECT 1 FROM growth_apply_executions WHERE status='verified' AND (finished_at IS NULL OR finished_at>=?) LIMIT 1",
                            (row["observed_at"],)).fetchone() is not None):
        return None
    if datetime.fromisoformat(row["observed_at"]).astimezone(balance.ZoneInfo("Europe/Moscow")).date() != now.astimezone(balance.ZoneInfo("Europe/Moscow")).date():
        return None
    return row


def _band(row: Any, policy: Any, metric: str) -> int:
    readings = budget.budget_thresholds({"available": True, "observation_scope": "CURRENT_BINDING",
        "policy": {"weekly_limit_minor": policy.weekly_limit_minor}, "confirmed_expenses_minor": row["confirmed_expenses_minor"],
        "active_commitments_minor": row["active_commitments_minor"]})
    return readings[metric+"_band"] or 0


def _record_locked(conn: Any, adapter: Any, expected: str) -> str:
    current = _monitor_binding(conn, adapter, fresh_identity=True)
    if current is None or current[3] != expected:
        return "NOT_AUTHORIZED"
    account, consent, policy, _ = current
    row = _observation(conn, adapter, policy, balance._now())
    if row is None:
        return "UNVERIFIED"
    from services.messenger.funding_warning_delivery import enqueue_budget_locked
    recorded = False
    for metric in ("spent", "allocated"):
        band = _band(row, policy, metric)
        if not band:
            continue
        key = (*warnings._key(account), row["week_start"], policy.version, metric)
        previous = conn.execute("""SELECT MAX(band) FROM growth_budget_warning_evidence
            WHERE account_digest=? AND provider_account_id=? AND week_start=? AND policy_version=? AND metric=?""", key).fetchone()
        if previous[0] is not None and int(previous[0]) >= band:
            continue
        warning_id = str(uuid4())
        conn.execute("""INSERT INTO growth_budget_warning_evidence(warning_id,account_digest,provider_account_id,week_start,policy_version,
            metric,band,actor_id,notification_version,observed_at,observation_digest,credential_digest,weekly_limit_minor,
            confirmed_expenses_minor,active_commitments_minor) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (warning_id,*key,band,consent["actor_id"],consent["version"],row["observed_at"],row["evidence_digest"],
             row["credential_digest"],policy.weekly_limit_minor,row["confirmed_expenses_minor"],row["active_commitments_minor"]))
        if not enqueue_budget_locked(conn, int(consent["actor_id"]), warning_id):
            raise PermissionError("budget warning authority changed")
        recorded = True
    return "RECORDED" if recorded else "NO_NEW_BAND"


def warning_recipient(conn: Any, actor: int, warning_id: str) -> tuple[str, str] | None:
    if not delivery_enabled():
        return None
    # The monitor flag controls provider reads, not already queued warnings.
    # Turning it off additionally blocks delivery conservatively.
    adapter = warnings._current_adapter(actor)
    budget._lock(conn, balance._now())
    current = _monitor_binding(conn, adapter, fresh_identity=True)
    if current is None:
        return None
    account, consent, policy, _ = current
    row = _observation(conn, adapter, policy, balance._now())
    item = conn.execute("SELECT * FROM growth_budget_warning_evidence WHERE warning_id=?", (warning_id,)).fetchone()
    if (row is None or item is None or int(consent["actor_id"]) != actor or int(item["actor_id"]) != actor
            or (item["account_digest"], item["provider_account_id"]) != warnings._key(account)
            or item["notification_version"] != consent["version"] or item["policy_version"] != policy.version
            or item["weekly_limit_minor"] != policy.weekly_limit_minor or item["week_start"] != row["week_start"]
            or item["observed_at"] != row["observed_at"] or item["observation_digest"] != row["evidence_digest"]
            or item["credential_digest"] != row["credential_digest"] or item["confirmed_expenses_minor"] != row["confirmed_expenses_minor"]
            or item["active_commitments_minor"] != row["active_commitments_minor"] or _band(row, policy, item["metric"]) != item["band"]):
        return None
    identity = conn.execute("SELECT external_user_id FROM account_channel_identities WHERE account_id=? AND platform=?",
                            (actor, consent["platform"])).fetchone()
    if identity is None:
        return None
    external = str(identity["external_user_id"])
    if recipient._recipient_binding(conn, actor, consent["platform"], external) != consent["recipient_digest"]:
        return None
    return consent["platform"], external


def warning_text(warning_id: str) -> str:
    with db() as conn:
        row = conn.execute("SELECT metric,band FROM growth_budget_warning_evidence WHERE warning_id=?", (warning_id,)).fetchone()
    if row is None or row["metric"] not in {"spent", "allocated"} or row["band"] not in {80,90,100}:
        raise ValueError("budget warning evidence unavailable")
    subject = "Фактические расходы" if row["metric"] == "spent" else "Расходы с обязательствами"
    return f"{subject} достигли {row['band']}% недельного рекламного лимита по подтверждённой сверке. /adbudget — подробности. Лимит не изменён; уведомление не списывает средства."


def run_scheduled_budget_warning() -> str:
    if not monitor_enabled():
        return "DISABLED"
    try:
        adapter = balance._adapter()
        now = balance._now()
        hour = int(now.timestamp()) // 3600 * 3600
        with db() as conn, tx(conn):
            balance._observation_lock(conn, now)
            budget._lock(conn, now)
            current = _monitor_binding(conn, adapter)
            if current is None:
                return "NOT_AUTHORIZED"
            account, consent, policy, binding = current
            actor = int(consent["actor_id"])
            initial = json.dumps({"binding": binding, "state": "STARTED"})
            claimed = conn.execute("""INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at
                WHERE engine_state.updated_at < excluded.updated_at""", (_MONITOR_KEY, initial, hour))
            if claimed.rowcount != 1:
                return "ALREADY_CHECKED"
        def authorize() -> None:
            with db() as conn:
                current = _monitor_binding(conn, adapter)
                if current is None or current[3] != binding:
                    raise PermissionError("budget monitor authorization changed")
        status = "UNVERIFIED"
        try:
            authorize()
            with db() as conn:
                identity_is_fresh = _identity(conn, account, actor, adapter, balance._now(), fresh=True) is not None
                existing = _observation(conn, adapter, policy, balance._now()) is not None
            if not identity_is_fresh:
                snapshot = balance._probe_with_adapter(actor, adapter, extra_authorize=authorize)
                if snapshot["state"] != "OBSERVED" or snapshot["currency"] != "RUB":
                    raise CampaignUnconfirmed("budget account identity unverified")
            if not existing:
                observed = balance._now()
                day = observed.astimezone(balance.ZoneInfo("Europe/Moscow")).date()
                costs, limits = adapter.weekly_budget_observation(date.fromisoformat(budget.week_start(observed)), day, authorize=authorize)
                checked = balance._now()
                authorize()
                if (not timedelta(0) <= checked-observed <= timedelta(seconds=120)
                        or checked.astimezone(balance.ZoneInfo("Europe/Moscow")).date() != day):
                    raise CampaignUnconfirmed("budget observation stale")
                gross = {cid: (cap*122+99)//100 for cid,cap in limits.items()}
                commitments = sum(max(0, cap-costs[cid]) for cid,cap in gross.items())
                def authorize_locked(conn: Any) -> None:
                    current = _monitor_binding(conn, adapter, fresh_identity=True)
                    if current is None or current[3] != binding:
                        raise PermissionError("budget observation authorization changed")
                budget.record_weekly_observation(account=adapter.account, observed_at=observed, confirmed_expenses_minor=sum(costs.values()),
                    active_commitments_minor=commitments, digest=warnings._digest([costs,limits]), credential_digest=_credential(adapter),
                    authorize_locked=authorize_locked)
            authorize()
            with db() as conn, tx(conn):
                now = balance._now()
                balance._observation_lock(conn, now)
                budget._lock(conn, now)
                status = _record_locked(conn, adapter, binding)
        except (PermissionError, CampaignUnconfirmed, ValueError):
            status = "UNVERIFIED"
        except budget.BudgetAdmissionBlocked:
            status = "UNVERIFIED"
        except (sqlite3.Error, OSError):
            status = "UNAVAILABLE"
        with db() as conn, tx(conn):
            conn.execute("UPDATE engine_state SET value=? WHERE key=? AND updated_at=? AND value=?",
                (json.dumps({"binding":binding,"state":status}), _MONITOR_KEY,hour,initial))
        return status
    except (PermissionError, CampaignUnconfirmed, ValueError):
        return "NOT_AUTHORIZED"
    except budget.BudgetAdmissionBlocked:
        return "NOT_AUTHORIZED"
    except (sqlite3.Error, OSError):
        return "UNAVAILABLE"
