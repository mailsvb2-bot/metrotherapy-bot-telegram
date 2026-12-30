from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if TYPE_CHECKING:
    from services.admin_ad_links import StudioExperimentScope
    from services.growth_unit_economics import VerifiedReceiptMoney

from services.commercial_funnel_contract import COMMERCIAL_STEP_EVENT_NAMES
from services.db import db
from services.probe_ledger import SYNTHETIC_USER_ID_RANGE
from services.funnel_analytics_indexes import (
    COMMERCIAL_FUNNEL_EVENT_NAMES,
    COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL,
)


DEFAULT_STEPS: list[str] = [
    "demo_sent",
    "demo_ack",
    "funnel_nudge_sent",
    "funnel_offer_sent",
    "funnel_deadline_sent",
    "funnel_lastcall_sent",
    "view_tariffs",
    "invoice_created",
    "payment_started",
    "invoice_paid",
    "payment_success",
    "successful_payment",
    "sub_paid",
]

_MONEY_CHAIN: tuple[tuple[str, str], ...] = (
    ("demo", "Открыли/получили демо"),
    ("listened", "Подтвердили демо"),
    ("offer", "Открыли предложение/тарифы"),
    ("checkout", "Создан checkout"),
    ("paid", "Оплатили пакет"),
)


def _sql_literals(values: tuple[str, ...]) -> str:
    return ", ".join("'" + value.replace("'", "''") + "'" for value in values)


def _event_count_sql(start_utc: str | None, end_utc: str | None) -> tuple[str, str]:
    if start_utc and end_utc:
        return (
            "SELECT COUNT(DISTINCT user_id) AS cnt FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at >= ? AND created_at < ?",
            "both",
        )
    if start_utc:
        return (
            "SELECT COUNT(DISTINCT user_id) AS cnt FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at >= ?",
            "start",
        )
    if end_utc:
        return (
            "SELECT COUNT(DISTINCT user_id) AS cnt FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at < ?",
            "end",
        )
    return ("SELECT COUNT(DISTINCT user_id) AS cnt FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ?", "none")


def _event_rows_sql(start_utc: str | None, end_utc: str | None) -> tuple[str, str]:
    if start_utc and end_utc:
        return (
            "SELECT user_id, name, meta, created_at FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at >= ? AND created_at < ? ORDER BY created_at ASC",
            "both",
        )
    if start_utc:
        return (
            "SELECT user_id, name, meta, created_at FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at >= ? ORDER BY created_at ASC",
            "start",
        )
    if end_utc:
        return (
            "SELECT user_id, name, meta, created_at FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? AND created_at < ? ORDER BY created_at ASC",
            "end",
        )
    return ("SELECT user_id, name, meta, created_at FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ? ORDER BY created_at ASC", "none")


def _date_params(mode: str, name: str, start_utc: str | None, end_utc: str | None) -> tuple[Any, ...]:
    if mode == "both":
        return (name, *SYNTHETIC_USER_ID_RANGE, start_utc, end_utc)
    if mode == "start":
        return (name, *SYNTHETIC_USER_ID_RANGE, start_utc)
    if mode == "end":
        return (name, *SYNTHETIC_USER_ID_RANGE, end_utc)
    return (name, *SYNTHETIC_USER_ID_RANGE)


def _row_value(row: Any, key: str, index: int) -> Any:
    try:
        return row[key]
    except (KeyError, TypeError, IndexError):
        try:
            return row[index]
        except (TypeError, IndexError):
            return None


def _commercial_counts(
    names: list[str],
    start_utc: str | None,
    end_utc: str | None,
) -> dict[str, int]:
    placeholders = ", ".join("?" for _ in names)
    sql = (
        "SELECT name, COUNT(DISTINCT user_id) AS cnt "
        "FROM events "
        f"WHERE name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL}) "
        f"AND name IN ({placeholders}) "
        "AND user_id<>0 AND user_id NOT BETWEEN ? AND ?"
    )
    params: list[Any] = [*names, *SYNTHETIC_USER_ID_RANGE]
    if start_utc:
        sql += " AND created_at >= ?"
        params.append(start_utc)
    if end_utc:
        sql += " AND created_at < ?"
        params.append(end_utc)
    sql += " GROUP BY name"

    out = {name: 0 for name in names}
    with db() as conn:
        rows = conn.execute(sql, tuple(params)).fetchall()
    for row in rows:
        name = str(_row_value(row, "name", 0) or "")
        if name in out:
            try:
                out[name] = int(_row_value(row, "cnt", 1) or 0)
            except (TypeError, ValueError):
                out[name] = 0
    return out


def _counts(names: list[str], start_utc: str | None = None, end_utc: str | None = None) -> dict[str, int]:
    if not names:
        return {}

    indexed_names = set(COMMERCIAL_FUNNEL_EVENT_NAMES)
    if set(names).issubset(indexed_names):
        return _commercial_counts(names, start_utc, end_utc)

    res: dict[str, int] = {n: 0 for n in names}
    sql, mode = _event_count_sql(start_utc, end_utc)
    with db() as conn:
        for name in names:
            row = conn.execute(sql, _date_params(mode, name, start_utc, end_utc)).fetchone()
            try:
                res[name] = int(_row_value(row, "cnt", 0) or 0) if row else 0
            except (TypeError, ValueError):
                logging.getLogger(__name__).exception("Bad row in funnel counts")
                res[name] = 0
    return res


def _paid_user_count(start_utc: str | None = None, end_utc: str | None = None) -> int:
    sql = "SELECT COUNT(DISTINCT user_id) AS cnt FROM payment_token_grants WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?"
    params: list[Any] = list(SYNTHETIC_USER_ID_RANGE)
    if start_utc:
        sql += " AND created_at >= ?"
        params.append(start_utc)
    if end_utc:
        sql += " AND created_at < ?"
        params.append(end_utc)
    with db() as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
    try:
        return int(_row_value(row, "cnt", 0) or 0) if row else 0
    except (TypeError, ValueError):
        return 0


def _strict_money_counts(
    start_utc: str | None,
    end_utc: str | None,
) -> dict[str, int]:
    """Count a real ordered demo cohort without rescanning the full events table.

    Each later milestone must occur after the previous milestone for the same user.
    Demo-listen evidence comes from both commercial telemetry and the canonical
    audio timeline: older live ``mood:done`` / cross-messenger confirmations
    already wrote ``manual_confirmed`` there even when they did not emit a
    ``demo_ack`` analytics event. Paid state comes from payment_token_grants, not
    from analytics events. The production partial index is usable because every
    events access explicitly carries the complete commercial-event predicate.
    """

    demo_names = _sql_literals(COMMERCIAL_STEP_EVENT_NAMES["demo"])
    listened_names = _sql_literals(COMMERCIAL_STEP_EVENT_NAMES["listened"])
    offer_names = _sql_literals(COMMERCIAL_STEP_EVENT_NAMES["offer"])
    checkout_names = _sql_literals(COMMERCIAL_STEP_EVENT_NAMES["checkout"])

    demo_where = [
        "user_id<>0 AND user_id NOT BETWEEN ? AND ?",
        f"name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL})",
        f"name IN ({demo_names})",
    ]
    demo_params: list[Any] = list(SYNTHETIC_USER_ID_RANGE)
    if start_utc:
        demo_where.append("created_at >= ?")
        demo_params.append(start_utc)
    if end_utc:
        demo_where.append("created_at < ?")
        demo_params.append(end_utc)

    listened_upper = ""
    offer_upper = ""
    checkout_upper = ""
    ordered_params: list[Any] = list(demo_params)
    if end_utc:
        listened_upper = " AND le.listened_at < ?"
        offer_upper = " AND e.created_at < ?"
        checkout_upper = " AND e.created_at < ?"
        ordered_params.extend([end_utc, end_utc, end_utc])

    paid_where = ["user_id<>0 AND user_id NOT BETWEEN ? AND ?"]
    ordered_params.extend(SYNTHETIC_USER_ID_RANGE)
    if start_utc:
        paid_where.append("created_at >= ?")
        ordered_params.append(start_utc)
    if end_utc:
        paid_where.append("created_at < ?")
        ordered_params.append(end_utc)

    sql = f"""
        WITH demos AS (
            SELECT user_id, MIN(created_at) AS demo_at
            FROM events
            WHERE {' AND '.join(demo_where)}
            GROUP BY user_id
        ),
        listen_evidence AS (
            SELECT user_id, created_at AS listened_at
            FROM events
            WHERE name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL})
              AND name IN ({listened_names})
            UNION ALL
            SELECT user_id, created_at AS listened_at
            FROM user_audio_timeline
            WHERE sequence_key='demo'
              AND event_type='manual_confirmed'
        ),
        listened AS (
            SELECT d.user_id, d.demo_at, MIN(le.listened_at) AS listened_at
            FROM demos AS d
            LEFT JOIN listen_evidence AS le
              ON le.user_id = d.user_id
             AND le.listened_at >= d.demo_at
             {listened_upper}
            GROUP BY d.user_id, d.demo_at
        ),
        offers AS (
            SELECT l.user_id, l.demo_at, l.listened_at, MIN(e.created_at) AS offer_at
            FROM listened AS l
            LEFT JOIN events AS e
              ON l.listened_at IS NOT NULL
             AND e.user_id = l.user_id
             AND e.name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL})
             AND e.name IN ({offer_names})
             AND e.created_at >= l.listened_at
             {offer_upper}
            GROUP BY l.user_id, l.demo_at, l.listened_at
        ),
        checkouts AS (
            SELECT o.user_id, o.demo_at, o.listened_at, o.offer_at,
                   MIN(e.created_at) AS checkout_at
            FROM offers AS o
            LEFT JOIN events AS e
              ON o.offer_at IS NOT NULL
             AND e.user_id = o.user_id
             AND e.name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL})
             AND e.name IN ({checkout_names})
             AND e.created_at >= o.offer_at
             {checkout_upper}
            GROUP BY o.user_id, o.demo_at, o.listened_at, o.offer_at
        ),
        paid_steps AS (
            SELECT user_id, MAX(created_at) AS paid_at
            FROM payment_token_grants
            WHERE {' AND '.join(paid_where)}
            GROUP BY user_id
        )
        SELECT
            COUNT(c.user_id) AS demo_users,
            COALESCE(SUM(CASE WHEN c.listened_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS listened_users,
            COALESCE(SUM(CASE WHEN c.offer_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS offer_users,
            COALESCE(SUM(CASE WHEN c.checkout_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS checkout_users,
            COALESCE(SUM(CASE WHEN c.checkout_at IS NOT NULL AND p.paid_at >= c.checkout_at THEN 1 ELSE 0 END), 0) AS paid_users,
            (SELECT COUNT(*) FROM paid_steps) AS paid_total
        FROM checkouts AS c
        LEFT JOIN paid_steps AS p ON p.user_id = c.user_id
    """.strip()

    with db() as conn:
        row = conn.execute(sql, tuple(ordered_params)).fetchone()

    keys = ("demo", "listened", "offer", "checkout", "paid", "paid_total")
    out: dict[str, int] = {}
    for index, key in enumerate(keys):
        try:
            out[key] = int(_row_value(row, key if key == "paid_total" else f"{key}_users", index) or 0)
        except (TypeError, ValueError):
            out[key] = 0
    return out


def _rate_chain(points: list[tuple[str, int]]) -> list[dict[str, Any]]:
    rates: list[dict[str, Any]] = []
    prev: int | None = None
    for name, value in points:
        if prev is None or prev == 0:
            pct = None
            dropped = None
        else:
            pct = value / prev * 100.0
            dropped = max(prev - value, 0)
        rates.append(
            {
                "step": name,
                "users": value,
                "from_prev_pct": round(pct, 1) if pct is not None else None,
                "dropped_from_prev": dropped,
            }
        )
        prev = value
    return rates


def measured_entry_snapshot(start_utc: str | None = None, end_utc: str | None = None, *,
                            as_of: datetime | None = None) -> dict[str, Any]:
    """Read the existing exact chooser owner, not a second raw event counter."""
    from services.growth_autopilot import verified_chooser_entry_snapshot

    snapshot = verified_chooser_entry_snapshot(start_utc, end_utc, as_of=as_of)
    counts = {platform: {"choices": 0, "starts": 0, "withdrawn": 0} for platform in ("telegram", "vk", "max")}
    for item in snapshot["items"]:
        for field in counts[item["platform"]]:
            counts[item["platform"]][field] += item[field]
    return {"complete": snapshot["complete"], "platforms": counts}


def measured_entry_breakdown(start_utc: str | None = None, end_utc: str | None = None) -> dict[str, Any]:
    """Compatibility for callers needing exact historical counts only.

    Missing or conflicting receipt evidence must never look like zero.
    """
    snapshot = measured_entry_snapshot(start_utc, end_utc)
    if not snapshot["complete"]:
        raise ValueError("Подтверждённый учёт выбора мессенджера неполон.")
    return {platform: {key: row[key] for key in ("choices", "starts")}
            for platform, row in snapshot["platforms"].items()}



def direct_entry_breakdown(start_utc: str | None = None, end_utc: str | None = None, *,
                           now: datetime | None = None, studio_scope: StudioExperimentScope | None = None) -> dict[str, Any]:
    """Strict direct-bot cohort, not a count of website visits or ad clicks."""
    from services.growth_conversion_event_bridge import _unique_entry_choice, measured_entry_progress
    from services.acquisition_attribution import registered_acquisition_dimensions
    from services.commercial_funnel_contract import GROUP_BY_DIMENSIONS
    from services.growth_conversion_event_bridge_core import canonical_evidence_time, parse_event_meta, trusted_start_attribution
    from services.admin_ad_links import resolve_ad_link_payload
    from services.growth_conversion_hub import _measurement_declined_since
    from services.growth_unit_economics import empty_receipt_money, add_receipt_money

    as_of = now or datetime.now(timezone.utc)
    if as_of.utcoffset() != timedelta(0):
        raise ValueError("direct cohort as-of is not UTC")
    horizons = (24, 168)
    mature_buckets: dict[int, dict[tuple[str, str], dict[str, Any]]] = {h: {} for h in horizons}
    immature = dict.fromkeys(horizons, 0)
    pending_by_link: dict[int, dict[tuple[str,str], int]] = {h:{} for h in horizons}
    maturity_complete = True

    counts = {platform: {"starts": 0, "demo_ack": 0, "tariff_open": 0, "paid": 0}
              for platform in ("telegram", "vk", "max")}
    groups: dict[tuple[str, ...], dict[str, Any]] = {}
    pending = 0
    conflicts = 0
    where = ["c.name='growth_direct_consent'", "s.name='funnel_start_command'",
             "c.user_id=s.user_id", "s.id>c.id", "s.source=c.source",
             "c.source IN ('telegram','vk','max')",
             "c.correlation_id LIKE ?", "s.user_id>0"]
    params: list[Any] = ["growth-measurement:%"]
    if start_utc:
        where.append("s.created_at>=?")
        params.append(start_utc)
    if end_utc:
        where.append("s.created_at<?")
        params.append(end_utc)
    if studio_scope is not None:
        patterns = studio_scope.patterns()
        where.append("(" + " OR ".join("(s.meta LIKE ? ESCAPE '!' OR c.meta LIKE ? ESCAPE '!')" for _ in patterns) + ")")
        params.extend(value for pattern in patterns for value in (pattern, pattern))
    with db() as conn:
        rows = conn.execute(
            "SELECT s.id,s.user_id,s.source,s.meta,s.correlation_id,s.created_at,c.meta AS consent_meta FROM events c JOIN events s "
            "ON s.correlation_id=c.correlation_id WHERE " + " AND ".join(where)
            + " ORDER BY c.id DESC LIMIT 2001", tuple(params),
        ).fetchall()
        if len(rows) > 2000:
            return {"complete": False, "platforms": counts, "reason": "bounded_evidence_limit"}
        for row in rows:
            entry = dict(row)
            if studio_scope is not None and not (
                studio_scope.includes(parse_event_meta(entry["meta"])) or studio_scope.includes(parse_event_meta(entry["consent_meta"]))
            ):
                continue
            proof = trusted_start_attribution(entry["meta"], source=entry["source"], correlation_id=entry["correlation_id"])
            if (proof.get("entry_kind") != "direct_bot" or not proof.get("measurement_receipt")
                    or not _unique_entry_choice(conn, entry)):
                conflicts += 1
                continue
            if _measurement_declined_since(conn, user_id=entry["user_id"], platform=entry["source"],
                                           after_event_id=entry["id"]):
                continue
            platform = entry["source"]
            dimensions = registered_acquisition_dimensions(parse_event_meta(entry["meta"]), actual_messenger=platform)
            group_key = tuple(dimensions[key] for key in GROUP_BY_DIMENSIONS)
            group = groups.setdefault(group_key, {**dimensions, **dict.fromkeys(("starts","demo_ack","tariff_open","paid"), 0),
                                                   "verified_ad_spend_minor": None, "profit_minor": None})
            counts[platform]["starts"] += 1
            group["starts"] += 1
            if studio_scope is not None:
                money: list[VerifiedReceiptMoney] = []
                outcomes, bridge_pending, valid_evidence = measured_entry_progress(conn, entry, as_of=as_of, money=money)
            else:
                outcomes, bridge_pending, valid_evidence = measured_entry_progress(conn, entry, as_of=as_of)
            kinds = outcomes.keys()
            pending += int(bridge_pending)
            conflicts += int(not valid_evidence)
            for kind in ("demo_ack", "tariff_open"):
                counts[platform][kind] += int(kind in kinds)
                group[kind] += int(kind in kinds)
            paid = int(bool(kinds & {"payment_success", "gift_paid"}))
            counts[platform]["paid"] += paid
            group["paid"] += paid
            meta = parse_event_meta(entry["meta"])
            registered = resolve_ad_link_payload(str(meta.get("payload") or ""), conn=conn)
            if ((studio_scope is not None and (meta.get("payload") not in studio_scope.payloads
                    or meta.get("experiment_id") != studio_scope.experiment_id))
                    or not registered or not meta.get("registered_link_id")
                    or any(meta.get(key) != registered.get(key) for key in (
                        "registered_link_id", "source", "campaign", "creative", "campaign_id", "creative_id", "ad_placement",
                        "ad_provider", "experiment_id", "variant_id",
                    )) or registered.get("destination_messenger") not in (None, "", platform)):
                # Historical or changed registration remains visible as gross
                # aggregate evidence, never assigned to a fabricated cohort.
                maturity_complete = False
                continue
            created = canonical_evidence_time(entry["created_at"])
            if created is None or created > as_of or any(
                when is None or not created <= when <= as_of for when in outcomes.values()
            ):
                maturity_complete = False
                continue
            for horizon in horizons:
                end = created+timedelta(hours=horizon)
                key = (str(registered["registered_link_id"]), platform)
                if end > as_of:
                    immature[horizon] += 1
                    if studio_scope is not None:
                        pending_by_link[horizon][key] = pending_by_link[horizon].get(key, 0)+1
                    continue
                bucket = mature_buckets[horizon].setdefault(key, {
                    **dimensions, "registered_link_id": key[0], "platform": platform,
                    "campaign": registered["campaign"], "creative": registered["creative"],
                    **dict.fromkeys(("mature_starts", "mature_demo_ack", "mature_tariff_open", "mature_paid",
                                     "mature_paid_yookassa", "mature_paid_stars"), 0),
                    "verified_ad_spend_minor": None, "cac_minor": None, "profit_minor": None,
                })
                if studio_scope is not None:
                    bucket.setdefault("money", empty_receipt_money())
                    bucket["experiment_id"] = registered["experiment_id"]
                    bucket["variant_id"] = registered["variant_id"]
                    add_receipt_money(bucket["money"], money, through=end)
                bucket["mature_starts"] += 1
                for kind in ("demo_ack", "tariff_open"):
                    when = outcomes.get(kind)
                    bucket["mature_"+kind] += int(when is not None and when <= end)
                bucket["mature_paid"] += int(any(
                    when is not None and when <= end for when in (outcomes.get("payment_success"), outcomes.get("gift_paid"))
                ))
                for kind in ("paid_yookassa", "paid_stars"):
                    when = outcomes.get(kind)
                    bucket["mature_"+kind] += int(when is not None and when <= end)
    complete = pending == 0 and conflicts == 0
    windows = {}
    for horizon in horizons:
        items = sorted(mature_buckets[horizon].values(), key=lambda row: (
            -row["mature_starts"], row["registered_link_id"], row["platform"],
        ))
        windows[horizon] = {
            "horizon_hours": horizon, "complete": complete and maturity_complete,
            "pending_starts": immature[horizon], "mature_starts": sum(row["mature_starts"] for row in items),
            "items": items,
        }
        if studio_scope is not None:
            windows[horizon]["pending_by_link"] = [
                {"registered_link_id": key[0], "platform": key[1], "pending": count}
                for key,count in sorted(pending_by_link[horizon].items())
            ]
    return {"complete": complete, "platforms": counts, "bridge_pending": pending,
            "evidence_conflicts": conflicts, "groups": [groups[key] for key in sorted(groups)],
            "maturity": windows[24], "maturity_168h": windows[168]}


def format_direct_entry_breakdown(report: dict[str, Any]) -> str:
    lines = ["Прямой вход в боты (согласованный локальный учёт, без сайта):"]
    if report.get("complete") is not True:
        lines.append("Доказательства пока неполны; числа прямых входов не подтверждены. Это не ноль переходов; результаты не для оптимизации.")
        if report.get("reason") == "bounded_evidence_limit":
            lines.append("Превышен безопасный предел проверки доказательств.")
        if report.get("bridge_pending"):
            lines.append(f"Ожидают обработки: {report['bridge_pending']}.")
        if report.get("evidence_conflicts"):
            lines.append(f"Не подтверждены локальные доказательства: {report['evidence_conflicts']}.")
        return "\n".join(lines)
    for platform, row in report.get("platforms", {}).items():
        lines.append(f"• {platform.upper()}: входы {row['starts']}, демо подтверждено {row['demo_ack']}, тариф {row['tariff_open']}, оплата {row['paid']}")
    for group in report.get("groups", [])[:5]:
        lines.append(f"• {group['ad_provider']} → {group['ad_placement']} → {group['destination_messenger']}, кампания {group['campaign_id']}, креатив {group['creative_id']}: входы {group['starts']}, оплаты {group['paid']}")
    for key in ("maturity", "maturity_168h"):
        window = report.get(key)
        if not window:
            continue
        hours = window["horizon_hours"]
        if window.get("complete") is not True:
            lines.append(f"Прямые входы, первые {hours} ч: окно неполно, числа не подтверждены, выводы отключены.")
            continue
        lines.append(f"Прямые входы, первые {hours} ч: зрелых {window['mature_starts']}; ещё созревают {window['pending_starts']}.")
        for item in window["items"][:3]:
            lines.append(f"• #{item['registered_link_id']} / {item['platform'].upper()}: входы {item['mature_starts']}, демо {item['mature_demo_ack']}, тариф {item['mature_tariff_open']}, оплата {item['mature_paid']}.")
    lines.append("Окна наблюдения отдельно, их числа не складываются. Расход и CAC прямых когорт не подтверждены.")
    lines.append("Оплата — подтверждённая выдача, до возвратов; не чистая выручка.")
    lines.append("Показы, клики и прибыль рекламных площадок здесь не подтверждаются.")
    return "\n".join(lines)


def conversion_report(
    start_utc: str | None = None,
    end_utc: str | None = None,
    *,
    steps: list[str] | None = None,
    as_of: datetime | None = None,
) -> dict[str, Any]:
    """Read-only commercial conversion report over canonical telemetry/money state."""

    from services.demo_analytics import ordered_demo_evidence

    snapshot_at = as_of or datetime.now(timezone.utc)
    if snapshot_at.utcoffset() != timedelta(0):
        raise ValueError("Некорректное время отчёта.")
    selected_steps = list(steps or DEFAULT_STEPS)
    counts = _counts(selected_steps, start_utc, end_utc)
    strict = _strict_money_counts(start_utc, end_utc)

    legacy_chain = _rate_chain(
        [
            ("demo_sent", int(counts.get("demo_sent", 0))),
            ("demo_ack", int(counts.get("demo_ack", 0))),
            ("view_tariffs", int(counts.get("view_tariffs", 0))),
            ("sub_paid", int(counts.get("sub_paid", 0))),
        ]
    )
    money_chain = _rate_chain(
        [
            ("demo", strict["demo"]),
            ("listened", strict["listened"]),
            ("offer", strict["offer"]),
            ("checkout", strict["checkout"]),
            ("paid", strict["paid"]),
        ]
    )

    return {
        "counts": counts,
        "chain": legacy_chain,
        "money_chain": money_chain,
        "ordered_demo_evidence": ordered_demo_evidence(start_utc, end_utc),
        "measured_entry": measured_entry_snapshot(start_utc, end_utc, as_of=snapshot_at),
        "direct_entry": direct_entry_breakdown(start_utc, end_utc, now=snapshot_at),
        "paid_users": strict["paid_total"],
        "strict_paid_users": strict["paid"],
        "start_utc": start_utc,
        "end_utc": end_utc,
    }


def format_conversion_report(report: dict[str, Any], *, title: str = "за 30 дней") -> str:
    labels = dict(_MONEY_CHAIN)
    chain = list(report.get("money_chain") or [])
    lines = ["💰 Воронка до оплаты", title, ""]

    for item in chain:
        step = str(item.get("step") or "")
        users = int(item.get("users") or 0)
        pct = item.get("from_prev_pct")
        dropped = item.get("dropped_from_prev")
        suffix = ""
        if pct is not None:
            suffix = f" — {float(pct):.1f}% от прошлого шага"
            if dropped:
                suffix += f", потеря {int(dropped)}"
        lines.append(f"• {labels.get(step, step)}: {users}{suffix}")

    paid_total = int(report.get("paid_users") or 0)
    strict_paid = int(report.get("strict_paid_users") or 0)
    lines.extend(["", f"Всего плативших за пакеты в периоде: {paid_total}"])
    if paid_total != strict_paid:
        lines.append(
            f"Из строгой демо-цепочки дошли до оплаты: {strict_paid}; остальные оплаты пришли другим путём или из более ранней когорты."
        )

    leaks = [
        item
        for item in chain[1:]
        if item.get("from_prev_pct") is not None and int(item.get("dropped_from_prev") or 0) > 0
    ]
    if leaks:
        worst = min(leaks, key=lambda item: float(item.get("from_prev_pct") or 0.0))
        step = str(worst.get("step") or "")
        lines.extend(
            [
                "",
                (
                    "🎯 Самый слабый последовательный переход: "
                    f"{labels.get(step, step)} — {float(worst.get('from_prev_pct') or 0.0):.1f}%"
                ),
            ]
        )
    elif chain and int(chain[0].get("users") or 0) > 0:
        lines.extend(["", "🎯 Явной точки потери в строгой демо-цепочке пока нет."])

    elif chain:
        lines.extend(["", "🎯 Недостаточно наблюдений для оценки потерь в строгой демо-цепочке."])

    if "ordered_demo_evidence" in report:
        evidence = report["ordered_demo_evidence"]
        lines.extend(["", "Доставки демо / подтверждения пользователем:",
                      f"• Первое: {evidence['first_delivered']} / {evidence['first_confirmed']}",
                      f"• Второе: {evidence['second_delivered']} / {evidence['second_confirmed']}",
                      "Доставкой считается также отправленная ссылка доступа. Подтверждение не доказывает воспроизведение."])
    if "measured_entry" in report:
        evidence = report["measured_entry"]
        lines.extend(["", "Согласованные рекламные переходы через выбор мессенджера:"])
        if not isinstance(evidence, dict) or evidence.get("complete") is not True:
            lines.append("Доказательства неполны или превышен лимит проверки. Числа не подтверждены; это не ноль переходов.")
        else:
            for platform, row in evidence["platforms"].items():
                lines.append(f"• {platform.upper()}: выбор {row['choices']} / вход {row['starts']}; отказ после входа {row['withdrawn']}.")
            lines.append("Когорта по дате выбора; время событий с точностью до секунды. Отказы сохранены как история, не основание для оптимизации.")
        lines.append("Пассивные просмотры лендинга не измеряются.")
    if "direct_entry" in report:
        lines.extend(["", format_direct_entry_breakdown(report["direct_entry"])])
    lines.extend(
        [
            "",
            "Строгая цепочка учитывает порядок событий одного пользователя; оплата подтверждается только payment_token_grants.",
        ]
    )
    return "\n".join(lines)



def _require_funnel_report(staff_id: int) -> None:
    from services.admin import is_superadmin, staff_roles
    from services.admin_permissions import admin_callback_allowed, get_allowed_perms

    owner = is_superadmin(staff_id)
    if not admin_callback_allowed(callback_data="admin:conversion", roles=staff_roles(staff_id),
                                  is_superadmin=owner, allowed_perms=None if owner else get_allowed_perms(staff_id)):
        raise PermissionError("Нет права на отчёт конверсии.")


def build_owner_funnel_report(period: str, *, staff_id: int) -> str:
    """Private native report through the same commercial conversion owner."""
    _require_funnel_report(staff_id)
    # The event ledger stores UTC seconds. Preserve the actual exclusive
    # read boundary instead of hiding entries committed in this same second;
    # neither timestamp precision nor a cross-query DB snapshot is implied.
    now = datetime.now(timezone.utc)
    if period == "today":
        start = now.replace(hour=0,minute=0,second=0,microsecond=0)
    elif period in ("week","month"):
        start = now-timedelta(days=7 if period=="week" else 30)
    elif period == "all":
        start = None
    else:
        raise ValueError("Некорректный период.")
    result = conversion_report(start.isoformat() if start else None, now.isoformat(), as_of=now)
    _require_funnel_report(staff_id)
    title = {"today":"с начала дня UTC","week":"за последние 7 дней","month":"за последние 30 дней","all":"за весь период"}[period]
    return format_conversion_report(result,title=title)+"\n\n/adfunding funnel today · week · month · all"


def _daypart_ru(hour: int) -> str:
    """Утро/день/вечер для аналитики."""
    h = int(hour) % 24
    if 5 <= h <= 11:
        return "утро"
    if 12 <= h <= 16:
        return "день"
    return "вечер"


def _commercial_event_rows(
    steps: list[str],
    start_utc: str | None,
    end_utc: str | None,
) -> list[Any]:
    placeholders = ", ".join("?" for _ in steps)
    sql = (
        "SELECT user_id, name, meta, created_at FROM events "
        f"WHERE name IN ({COMMERCIAL_FUNNEL_EVENT_PREDICATE_SQL}) "
        f"AND name IN ({placeholders}) "
        "AND user_id<>0 AND user_id NOT BETWEEN ? AND ?"
    )
    params: list[Any] = [*steps, *SYNTHETIC_USER_ID_RANGE]
    if start_utc:
        sql += " AND created_at >= ?"
        params.append(start_utc)
    if end_utc:
        sql += " AND created_at < ?"
        params.append(end_utc)
    sql += " ORDER BY created_at ASC"
    with db() as conn:
        return list(conn.execute(sql, tuple(params)).fetchall())


def _breakdown_step(name: str) -> str | None:
    if name in COMMERCIAL_STEP_EVENT_NAMES["demo"]:
        return "demo_sent"
    if name in COMMERCIAL_STEP_EVENT_NAMES["listened"]:
        return "demo_ack"
    if name in COMMERCIAL_STEP_EVENT_NAMES["offer"]:
        return "view_tariffs"
    if name in COMMERCIAL_STEP_EVENT_NAMES["paid_event"]:
        return "sub_paid"
    return None


def conversion_breakdown(
    start_utc: str | None = None,
    end_utc: str | None = None,
    *,
    tz_name: str = "Europe/Moscow",
) -> dict[str, Any]:
    """Разрез конверсии по kind (work/home) и daypart (утро/день/вечер)."""

    tz = ZoneInfo(tz_name)
    steps = ["demo_sent", "demo_ack", "view_tariffs", "sub_paid"]
    source_events = tuple(
        dict.fromkeys(
            COMMERCIAL_STEP_EVENT_NAMES["demo"]
            + COMMERCIAL_STEP_EVENT_NAMES["listened"]
            + COMMERCIAL_STEP_EVENT_NAMES["offer"]
            + COMMERCIAL_STEP_EVENT_NAMES["paid_event"]
        )
    )

    per_user: dict[int, dict[str, Any]] = {}
    rows = _commercial_event_rows(list(source_events), start_utc, end_utc)
    for row in rows:
        uid = int(_row_value(row, "user_id", 0) or 0)
        name = str(_row_value(row, "name", 1) or "").strip()
        canonical_step = _breakdown_step(name)
        if not canonical_step:
            continue
        meta_raw = _row_value(row, "meta", 2) or "{}"
        ts_raw = str(_row_value(row, "created_at", 3) or "")
        try:
            meta = json.loads(meta_raw) if isinstance(meta_raw, str) else {}
        except json.JSONDecodeError:
            meta = {}

        user = per_user.setdefault(uid, {"seen": set(), "touch": None})
        user["seen"].add(canonical_step)

        if canonical_step in ("demo_sent", "demo_ack"):
            kind = str(meta.get("kind") or "").strip().lower() or "unknown"
            if kind not in ("work", "home"):
                kind = "unknown"
            try:
                normalized_ts = ts_raw[:-1] + "+00:00" if ts_raw.endswith("Z") else ts_raw
                dt = datetime.fromisoformat(normalized_ts)
            except ValueError:
                dt = None
            if user["touch"] is None or (
                canonical_step == "demo_ack" and user["touch"].get("source") != "demo_ack"
            ):
                hour = None
                if dt is not None:
                    try:
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=ZoneInfo("UTC"))
                        hour = dt.astimezone(tz).hour
                    except (ZoneInfoNotFoundError, ValueError):
                        hour = None
                user["touch"] = {
                    "kind": kind,
                    "hour": hour,
                    "daypart": _daypart_ru(hour if hour is not None else 12),
                    "source": canonical_step,
                }

    by_kind: dict[str, dict[str, int]] = {
        key: {step: 0 for step in steps} for key in ("work", "home", "unknown")
    }
    by_daypart: dict[str, dict[str, int]] = {
        key: {step: 0 for step in steps} for key in ("утро", "день", "вечер")
    }

    for user in per_user.values():
        touch = user.get("touch") or {"kind": "unknown", "daypart": "день"}
        kind = touch.get("kind") or "unknown"
        daypart = touch.get("daypart") or "день"
        seen = user.get("seen") or set()
        for step in steps:
            if step in seen:
                by_kind.setdefault(kind, {key: 0 for key in steps})[step] += 1
                by_daypart.setdefault(daypart, {key: 0 for key in steps})[step] += 1

    return {
        "steps": steps,
        "by_kind": by_kind,
        "by_daypart": by_daypart,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "tz": tz_name,
    }


__all__ = [
    "DEFAULT_STEPS",
    "conversion_breakdown",
    "conversion_report",
    "format_conversion_report",
]
