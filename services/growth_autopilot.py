from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from services.admin_ad_links import StudioExperimentScope
    from services.growth_unit_economics import VerifiedReceiptMoney

from services.db import db
from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN
from services.growth_autopilot_core import (
    SAFE_AUTOPILOT_MODE,
    build_growth_action_cards,
    data_confidence,
    data_gaps,
    diagnose_growth_snapshot,
    find_growth_action_card,
    format_growth_action_card,
    format_growth_action_inbox,
    format_growth_autopilot_report,
    parse_ad_spend_to_minor,
    pct,
    safe_int,
)
from services.growth_creative_diagnostics import (
    build_creative_diagnostics,
    build_cross_platform_attribution, build_verified_acquisition_cohorts,
    format_creative_diagnostics,
    format_cross_platform_attribution, format_verified_acquisition_cohorts,
)

log = logging.getLogger(__name__)

_PERIOD_DAYS: dict[str, int | None] = {
    "today": 0,
    "week": 7,
    "month": 30,
    "all": None,
}

_CREATIVE_EVENT_NAMES = (
    "ad_click_redirect",
    "messenger_choice",
    "funnel_start_command",
    "demo_sent",
    "demo_ack",
    "sub_menu_open",
    "funnel_tariffs_command",
    "payment_success",
    "gift_paid",
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _period_start(period: str, *, now: datetime | None = None) -> str | None:
    normalized = normalize_period(period)
    now = now or _utc_now()
    if normalized == "today":
        return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).isoformat()
    days = _PERIOD_DAYS.get(normalized)
    if days is None:
        return None
    return (now - timedelta(days=int(days))).isoformat()


def normalize_period(period: str | None) -> str:
    value = (period or "today").strip().lower()
    return value if value in _PERIOD_DAYS else "today"


def _rowdict(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except (TypeError, ValueError):
        return None


def _rows(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in items or []:
        item = _rowdict(row)
        if item is not None:
            out.append(item)
    return out


def _table_columns(conn: Any, table: str) -> set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except (sqlite3.Error, OSError, TypeError):
        log.debug("table info read failed for %s", table, exc_info=True)
        return set()


def _fetch_rows(sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]] | None:
    try:
        with db() as conn:
            rows = conn.execute(sql, params).fetchall()
            converted = _rows(rows)
            return converted if len(converted) == len(rows) else None
    except (sqlite3.Error, OSError, TypeError):
        log.debug("growth autopilot query unavailable", exc_info=True)
        return None


def _event_counts(period: str, *, now: datetime | None = None) -> dict[str, int | None]:
    start = _period_start(period, now=now)
    names = ("funnel_start_command", "demo_sent", "demo_ack", "sub_menu_open",
             "funnel_tariffs_command", "payment_started", "payment_success", "gift_paid",
             "gift_redeemed", "ad_click_redirect")
    params = (*names, SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX)
    where = f"name IN ({','.join('?' for _ in names)}) AND (user_id IS NULL OR user_id NOT BETWEEN ? AND ?)"
    if start:
        where += " AND COALESCE(created_at, '') >= ?"
        params += (start,)
    rows = _fetch_rows(f"SELECT name,COUNT(DISTINCT user_id) AS users,COUNT(*) AS total FROM events WHERE {where} GROUP BY name", params)
    if rows is None:
        return dict.fromkeys(names)
    out: dict[str, int | None] = dict.fromkeys(names, 0)
    for row in rows:
        name = row.get("name")
        count = row.get("total" if name == "ad_click_redirect" else "users")
        if name not in out or type(count) is not int or count < 0:
            return dict.fromkeys(names)
        out[name] = count
    return out


def _creative_event_rows(period: str, *, limit: int = 500, now: datetime | None = None) -> list[dict[str, Any]] | None:
    start = _period_start(period, now=now)
    try:
        with db() as conn:
            cols = _table_columns(conn, "events")
            if not {"id", "name", "user_id", "created_at"}.issubset(cols):
                return None
            select_cols = ["name"]
            for optional in ("user_id", "meta", "payload", "created_at"):
                if optional in cols:
                    select_cols.append(optional)
            placeholders = ",".join("?" for _ in _CREATIVE_EVENT_NAMES)
            conditions = [f"name IN ({placeholders})"]
            params: list[Any] = list(_CREATIVE_EVENT_NAMES)
            conditions.append("(user_id IS NULL OR user_id NOT BETWEEN ? AND ?)")
            params.extend((SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX))
            if start and "created_at" in cols:
                conditions.append("COALESCE(created_at, '') >= ?")
                params.append(start)
            sql = (
                f"SELECT {', '.join(select_cols)} FROM events "
                f"WHERE {' AND '.join(conditions)} "
                "ORDER BY id DESC LIMIT ?"
            )
            params.append(int(limit)+1)
            return _rows(conn.execute(sql, tuple(params)).fetchall())
    except (sqlite3.Error, OSError, TypeError):
        log.debug("creative event rows unavailable", exc_info=True)
        return None


def _verified_acquisition_window(*, start: str | None, end: str | None = None,
                                 tracking_payload: str | None = None,
                                 attribution: dict[str, str] | None = None,
                                 horizon_hours: int | None = None,
                                 studio_scope: StudioExperimentScope | None = None,
                                 as_of_utc: datetime | None = None,
                                 entry_only: bool = False) -> dict[str, Any]:
    """Exact bounded acquisition receipts from the existing event and conversion owners.

    A campaign label is not a link identity.  Only the registered short
    payload stored in the consent receipt may identify an individual link.
    """
    from services.admin_ad_links import resolve_ad_link_payload
    from services.growth_conversion_event_bridge import _single_receipt_choice, _unique_entry_choice, measured_entry_progress
    from services.growth_conversion_event_bridge_core import canonical_evidence_time, parse_event_meta, trusted_start_attribution
    from services.growth_conversion_hub import _measurement_declined_since

    if entry_only and (studio_scope is not None or horizon_hours is not None or tracking_payload is not None):
        raise ValueError("Entry-only report cannot classify commercial outcomes.")
    if horizon_hours is not None and horizon_hours not in (24, 168):
        raise ValueError("Некорректное окно наблюдения.")
    if studio_scope is not None and (horizon_hours not in (24,168) or tracking_payload is not None):
        raise ValueError("Некорректный диапазон эксперимента.")

    quoted_payload = '%"' + tracking_payload.replace("!", "!!").replace("_", "!_").replace("%", "!%") + '"%' if tracking_payload else ""
    params: tuple[str,...] = ("growth-measurement:%", start or "", end or "", end or "", tracking_payload or "", quoted_payload)
    # A chooser/start pair is a different denominator from direct starts;
    # after either entry, exactly the same event/payment owner proves outcomes.
    sql = """
        WITH choices AS (
          SELECT id,correlation_id,meta,created_at FROM events e
           WHERE e.name='messenger_choice' AND e.source='growth_redirect' AND e.user_id=0
             AND e.correlation_id LIKE ? AND e.created_at>=? AND (?='' OR e.created_at<?)
             AND (?='' OR e.meta LIKE ? ESCAPE '!')
           ORDER BY id DESC LIMIT 2001
        )
        SELECT c.id AS choice_id,c.correlation_id,c.meta,c.created_at,
           (SELECT COUNT(*) FROM events s WHERE s.correlation_id=c.correlation_id AND s.name='funnel_start_command') AS starts,
           (SELECT s.id FROM events s WHERE s.correlation_id=c.correlation_id AND s.name='funnel_start_command'
                  AND s.id>c.id ORDER BY s.id LIMIT 1) AS start_id
        FROM choices c ORDER BY c.id DESC
    """
    if studio_scope is not None:
        patterns = studio_scope.patterns()
        # Bounded candidate selection by exact registered short payload or
        # claimed experiment. All dimensions are checked below.
        choice_candidates = " OR ".join("e.meta LIKE ? ESCAPE '!'" for _ in patterns)
        start_candidates = " OR ".join("ss.meta LIKE ? ESCAPE '!'" for _ in patterns)
        clause = (" AND ((" + choice_candidates + ") OR EXISTS(SELECT 1 FROM events ss "
                  "WHERE ss.correlation_id=e.correlation_id AND ss.name='funnel_start_command' "
                  "AND ss.source IN ('telegram','vk','max') AND ss.user_id>0 AND (" + start_candidates + "))) ")
        sql = sql.replace("ORDER BY id DESC LIMIT 2001", clause + "ORDER BY id DESC LIMIT 2001")
        params = (*params, *patterns, *patterns)
    as_of = as_of_utc or _utc_now()
    if as_of.utcoffset() != timedelta(0):
        raise ValueError("Некорректное время отчёта.")
    try:
        with db() as conn:
            rows = _rows(conn.execute(sql, params).fetchall())
            complete = len(rows) <= 2000
            if entry_only and not complete:
                return build_verified_acquisition_cohorts([], complete=False, now=as_of)
            selected = rows[:2000]
            if studio_scope is not None:
                scoped=[]
                for row in selected:
                    if studio_scope.includes(parse_event_meta(row.get("meta"))):
                        scoped.append(row)
                    elif row["starts"]==1 and row.get("start_id") is not None:
                        # A corrupted choice cannot hide an exact selected
                        # start. Let the usual receipt/registration proof veto.
                        start_row=conn.execute("SELECT meta FROM events WHERE id=?",(row["start_id"],)).fetchone()
                        if start_row is not None and studio_scope.includes(parse_event_meta(start_row["meta"])):
                            scoped.append(row)
                    elif row["starts"]>1:
                        complete=False
                selected=scoped
            if tracking_payload is not None:
                exact = []
                for row in selected:
                    meta = parse_event_meta(row.get("meta"))
                    if not meta:
                        complete = False
                        continue
                    if meta.get("payload") == tracking_payload:
                        exact.append(row)
                selected = exact
                if not attribution or not all(key in attribution for key in ("source", "campaign", "creative")):
                    return build_verified_acquisition_cohorts([], complete=False, now=as_of, horizon_hours=horizon_hours)
                link = {**attribution, "payload": tracking_payload}
            else:
                link = None
            for row in selected:
                # The event stores the chosen destination even when the link
                # was not restricted to one messenger. Resolve the actual
                # registration for every choice, including abandoned entries.
                meta = parse_event_meta(row.get("meta"))
                unique = _single_receipt_choice(conn, row["correlation_id"])
                choice_at = canonical_evidence_time(row["created_at"])
                if (unique.get("id") != row["choice_id"] or unique.get("name") != "messenger_choice"
                        or unique.get("source") != "growth_redirect" or unique.get("user_id") != 0
                        or unique.get("meta") != row["meta"] or unique.get("created_at") != row["created_at"]
                        or choice_at is None or choice_at > as_of):
                    complete = False
                    row["receipt_invalid"] = True
                    continue
                registered = resolve_ad_link_payload(str(meta.get("payload") or ""), conn=conn)
                if ((studio_scope is not None and (meta.get("payload") not in studio_scope.payloads
                        or meta.get("experiment_id") != studio_scope.experiment_id))
                        or not registered or not meta.get("registered_link_id")
                        or any(meta.get(key) != registered.get(key) for key in (
                            "registered_link_id", "source", "campaign", "creative", "campaign_id",
                            "creative_id", "ad_provider", "ad_placement", "experiment_id", "variant_id",
                        )) or registered.get("destination_messenger") not in (None, "", meta.get("messenger"))):
                    complete = False
                    row["registration_invalid"] = True
                outcome_fields = ("demo_ack", "tariff_open", "paid_yookassa", "paid_stars")
                row.update(dict.fromkeys(outcome_fields, False))
                row.update({field+"_at": None for field in outcome_fields})
                if row["starts"] != 1:
                    if row["starts"] > 1:
                        complete = False
                    continue
                raw = conn.execute("SELECT id,user_id,source,meta,correlation_id,created_at FROM events WHERE id=?",
                                   (row["start_id"],)).fetchone()
                entry = dict(raw) if raw else {}
                proof = trusted_start_attribution(entry.get("meta"), source=entry.get("source"),
                                                  correlation_id=entry.get("correlation_id"))
                start_at = canonical_evidence_time(entry.get("created_at"))
                if (not entry or not proof.get("measurement_receipt") or proof.get("entry_kind") == "direct_bot"
                        or start_at is None or start_at < choice_at or start_at > as_of
                        or not _unique_entry_choice(conn, entry)):
                    complete = False
                    row["starts"] = 2
                    continue
                row["start_at"] = entry["created_at"]
                row["withdrawn"] = _measurement_declined_since(conn, user_id=entry["user_id"], platform=entry["source"],
                                                               after_event_id=entry["id"])
                if row["withdrawn"] or entry_only:
                    # Entry proof is independent of payment projection. Money
                    # after withdrawal remains financial, not link attribution.
                    continue
                if studio_scope is not None:
                    money: list[VerifiedReceiptMoney] = []
                    outcomes, pending, valid = measured_entry_progress(conn, entry, as_of=as_of, require_start_projection=False, money=money)
                    row["verified_money"] = money
                else:
                    outcomes, pending, valid = measured_entry_progress(conn, entry, as_of=as_of, require_start_projection=False)
                row["bridge_pending"] = pending
                if not valid:
                    complete = False
                for field in outcome_fields:
                    row[field] = field in outcomes
                    row[field+"_at"] = outcomes.get(field)
        return build_verified_acquisition_cohorts(selected, complete=complete, now=as_of, link=link, horizon_hours=horizon_hours,
                                                    include_money=studio_scope is not None)
    except (sqlite3.Error, OSError, TypeError):
        log.debug("verified acquisition receipts unavailable", exc_info=True)
        return build_verified_acquisition_cohorts([], complete=False, now=as_of, horizon_hours=horizon_hours)


def verified_chooser_entry_snapshot(start: str | None = None, end: str | None = None, *,
                                    as_of: datetime | None = None) -> dict[str, Any]:
    """Canonical choice-date entry projection, without querying payment/bridge outcomes."""
    return _verified_acquisition_window(start=start, end=end, entry_only=True, as_of_utc=as_of)


def _verified_acquisition_snapshot(period: str, *, start_utc: datetime | None = None,
                                   end_utc: datetime | None = None, link: dict[str, Any] | None = None,
                                   horizon_hours: int | None = None,
                                   studio_scope: StudioExperimentScope | None = None,
                                   as_of_utc: datetime | None = None) -> dict[str, Any]:
    # Freeze the relative period and its evidence cut-off at one UTC instant.
    # A midnight rollover or a long read must not silently change its range.
    as_of = as_of_utc or _utc_now()
    start = start_utc.isoformat() if start_utc else _period_start(period, now=as_of)
    result = _verified_acquisition_window(
        start=start,
        end=end_utc.isoformat() if end_utc else None, tracking_payload=link["payload"] if link else None,
        attribution={key: link[key] for key in ("source", "campaign", "creative")} if link else None,
        horizon_hours=horizon_hours, studio_scope=studio_scope, as_of_utc=as_of,
    )
    return {**result, "period_start_utc": start, "period_end_exclusive_utc": end_utc.isoformat() if end_utc else None,
            "observed_through_utc": as_of.isoformat()}


def _demo_counts(period: str, *, now: datetime | None = None) -> dict[str, int | None]:
    start = _period_start(period, now=now)
    names = ("sent_users", "sent_total", "ack_users", "ack_total")
    # Sends and acknowledgements are independent activity observations.
    # A user can finish yesterday's demo today.
    params = (start or "", start or "", SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX)
    rows = _fetch_rows("""WITH observed AS (
        SELECT user_id,
          CASE WHEN COALESCE(sent_at_utc, '') <> '' AND sent_at_utc >= ? THEN 1 ELSE 0 END AS sent,
          CASE WHEN COALESCE(ack_at_utc, '') <> '' AND ack_at_utc >= ?
                    AND ack_at_utc >= sent_at_utc THEN 1 ELSE 0 END AS ack
        FROM demo_events WHERE user_id NOT BETWEEN ? AND ?
    ) SELECT COUNT(DISTINCT CASE WHEN sent=1 THEN user_id END) AS sent_users,
        COUNT(CASE WHEN sent=1 THEN 1 END) AS sent_total,
        COUNT(DISTINCT CASE WHEN ack=1 THEN user_id END) AS ack_users,
        COUNT(CASE WHEN ack=1 THEN 1 END) AS ack_total FROM observed""", params)
    if rows is None or len(rows) != 1 or any(type(rows[0].get(k)) is not int or rows[0][k] < 0 for k in names):
        return dict.fromkeys(names)
    return {k: rows[0][k] for k in names}


def _payment_evidence(period: str, *, now: datetime | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from services.admin_growth_ops import read_payment_evidence_in_conn

    try:
        with db() as conn:
            return read_payment_evidence_in_conn(conn, start=_period_start(period, now=now))
    except (sqlite3.Error, OSError):
        log.warning("growth payment evidence unavailable", exc_info=True)
        return {"payments": 0, "paid_users": 0, "revenue_minor": 0,
                "status_source": "error", "evidence_available": False}, []


def _ad_link_summary(period: str, *, limit: int = 50, now: datetime | None = None) -> dict[str, Any]:
    start = _period_start(period, now=now)
    where = "WHERE COALESCE(created_at, '') >= ?" if start else ""
    params: tuple[Any, ...] = (start, int(limit)+1) if start else (int(limit)+1,)
    rows = _fetch_rows(
        f"""
        SELECT source, campaign, creative, ad_spend, start_payload, url, created_at
        FROM admin_ad_links
        {where}
        ORDER BY id DESC
        LIMIT ?
        """.strip(),
        params,
    )
    available = rows is not None
    complete = available and len(rows or []) <= limit
    rows = (rows or [])[:limit]
    spend_minor = 0
    with_spend = 0
    latest: list[dict[str, Any]] = []
    by_source: dict[str, dict[str, Any]] = {}
    for row in rows:
        parsed = parse_ad_spend_to_minor(row.get("ad_spend"))
        source = str(row.get("source") or "unknown")
        bucket = by_source.setdefault(source, {"source": source, "links": 0, "with_spend": 0, "spend_minor": 0})
        bucket["links"] += 1
        if parsed is not None:
            with_spend += 1
            spend_minor += parsed
            bucket["with_spend"] += 1
            bucket["spend_minor"] += parsed
        item = dict(row)
        item["parsed_spend_minor"] = parsed
        latest.append(item)
    return {
        "evidence_available": available, "complete": complete,
        "links": len(rows),
        "with_spend": with_spend,
        "without_spend": max(0, len(rows) - with_spend),
        "spend_minor_low_confidence": spend_minor,
        "by_source": sorted(by_source.values(), key=lambda x: str(x.get("source"))),
        "latest": latest[:10],
    }



def _safe_segments() -> dict[str, int]:
    try:
        from services.segments import segment_counts
    except ImportError:
        log.debug("segment counts import unavailable", exc_info=True)
        return {}
    try:
        return {str(k): safe_int(v) for k, v in (segment_counts(limit_users=5000) or {}).items()}
    except (sqlite3.Error, OSError, TypeError):
        log.debug("segment counts unavailable", exc_info=True)
        return {}


def _safe_funnel2() -> dict[str, Any]:
    try:
        from services.funnel2_analytics import scenario_counts
    except ImportError:
        log.debug("funnel2 counts import unavailable", exc_info=True)
        return {}
    try:
        return dict(scenario_counts() or {})
    except (sqlite3.Error, OSError, TypeError):
        log.debug("funnel2 counts unavailable", exc_info=True)
        return {}


def build_growth_autopilot_snapshot(period: str = "today") -> dict[str, Any]:
    """Build a read-only Growth Autopilot evidence snapshot.

    No writes, no external calls, no budget mutations.
    """

    from services.growth_autopilot_policy import read_policy, recommendations_allowed
    policy_at_start = read_policy()
    period = normalize_period(period)
    # Use one relative-period reference instant for every projection. These
    # are separate reads of current state, not a transaction-wide snapshot.
    period_reference = _utc_now()
    start = _period_start(period, now=period_reference)
    events = _event_counts(period, now=period_reference)
    demo = _demo_counts(period, now=period_reference)
    payments, access_alert_rows = _payment_evidence(period, now=period_reference)
    ad_links = _ad_link_summary(period, now=period_reference)
    creative_event_rows = _creative_event_rows(period, now=period_reference)
    creative_diagnostics = build_creative_diagnostics(ad_links=ad_links, event_rows=(creative_event_rows or [])[:500])
    creative_diagnostics["evidence_available"] = creative_event_rows is not None and ad_links["evidence_available"]
    creative_diagnostics["complete"] = creative_diagnostics["evidence_available"] and len(creative_event_rows or []) <= 500 and ad_links["complete"] and len(ad_links["latest"]) == ad_links["links"]
    acquisition = _verified_acquisition_snapshot(period, horizon_hours=24, as_of_utc=period_reference)
    from services.funnel_analytics import direct_entry_breakdown

    try:
        direct = direct_entry_breakdown(start, now=period_reference)
    except (sqlite3.Error, OSError):
        direct = {"complete": False, "platforms": {}}
    segments = _safe_segments()
    funnel2 = _safe_funnel2()

    raw_complete = all(value is not None for value in (*events.values(), *demo.values()))
    def maximum(*values: int | None) -> int | None:
        return max(values) if all(value is not None for value in values) else None
    def ratio(part: int | None, whole: int | None) -> float | None:
        return pct(part, whole) if part is not None and whole is not None else None
    ad_clicks = events.get("ad_click_redirect")
    start_users = events.get("funnel_start_command")
    demo_sent = maximum(demo.get("sent_users"), events.get("demo_sent"))
    demo_ack = maximum(demo.get("ack_users"), events.get("demo_ack"))
    tariff_open = maximum(events.get("sub_menu_open"), events.get("funnel_tariffs_command"))
    pay_click = events.get("payment_started")
    paid = safe_int(payments.get("paid_users")) if payments.get("evidence_available") is not False else None
    funnel = {
        "evidence_available": raw_complete,
        "ad_clicks": ad_clicks, "start_users": start_users,
        "demo_sent_users": demo_sent, "demo_ack_users": demo_ack,
        "tariff_open_users": tariff_open, "payment_started_users": pay_click, "paid_users": paid,
        # Organic and returning users are not an advertising cohort.
        "click_to_start_pct": None,
        "verified_choice_to_start_pct": pct(acquisition["starts"], acquisition["choices"]) if acquisition["complete"] else None,
        "start_to_demo_pct": ratio(demo_sent, start_users), "demo_to_ack_pct": ratio(demo_ack, demo_sent),
        "ack_to_tariff_pct": ratio(tariff_open, demo_ack), "tariff_to_paid_pct": ratio(paid, tariff_open),
        "start_to_paid_pct": ratio(paid, start_users),
    }

    quality: dict[str, Any] = {
        "mode": SAFE_AUTOPILOT_MODE,
        "external_writes_enabled": False,
        "budget_writes_enabled": False,
        "conversion_postbacks_enabled": False,
        "confidence": data_confidence(ad_links=ad_links, payments=payments, funnel=funnel),
        "gaps": data_gaps(ad_links=ad_links, payments=payments, funnel=funnel),
    }

    if not raw_complete or not ad_links["complete"]:
        quality["confidence"] = "low"
    if acquisition.get("bridge_pending_choices"):
        quality["gaps"].append("Ещё не обработаны события согласованных переходов: повторить локальный отчёт после фоновой сверки. Данные не означают, что демо или тарифы не открывали.")
    if not acquisition["complete"] or not acquisition["choices"]:
        if acquisition["complete"] and direct.get("maturity", {}).get("complete") and direct["maturity"]["mature_starts"]:
            quality["gaps"].append("Нет подтверждённых выборов сайта; локальная диагностика прямых входов доступна отдельно. CAC/ROMI и расход не подтверждены.")
        else:
            quality["gaps"].append("Нет полной подтверждённой рекламной когорты; не делать выводы о CAC/ROMI или росте бюджета по общим событиям.")
        quality["confidence"] = "low" if not acquisition["complete"] else "medium" if quality["confidence"] == "high" else quality["confidence"]
    if not direct.get("maturity", {}).get("complete"):
        quality["gaps"].append("Доказательства прямых входов неполны; рекомендации по их зрелым когортам отключены.")
    snapshot = {
        "ok": True,
        "period": period,
        "generated_at_utc": _utc_now().isoformat(),
        "period_start_utc": start,
        "period_reference_utc": period_reference.isoformat(),
        "period_read_basis": "independent_current_state_reads",
        "autopilot_mode": SAFE_AUTOPILOT_MODE,
        "data_quality": quality,
        "ad_links": ad_links,
        "creative_diagnostics": creative_diagnostics,
        "verified_acquisition": acquisition,
        "direct_entry": direct,
        "cross_platform_attribution": build_cross_platform_attribution(acquisition),
        "funnel": funnel,
        "payments": payments,
        "access_alerts": {"count": safe_int(payments.get("fulfillment_review_count")), "rows": access_alert_rows[:5], "available": payments.get("evidence_available")},
        "segments": segments,
        "funnel2": funnel2,
    }
    from services.growth_budget_reservations import read_budget_admin_snapshot
    from services.growth_autopilot_core import budget_admission_context
    snapshot["budget_readiness"] = budget_admission_context(read_budget_admin_snapshot())
    policy_at_end = read_policy()
    snapshot["recommendation_policy"] = policy_at_end
    snapshot["recommendations"] = (diagnose_growth_snapshot(snapshot)
        if policy_at_start == policy_at_end and recommendations_allowed(policy_at_end) else [])
    latest_policy = read_policy()
    if latest_policy != policy_at_end:
        snapshot["recommendation_policy"] = latest_policy
        snapshot["recommendations"] = []
    return snapshot


def build_growth_autopilot_report(period: str = "today") -> str:
    return _render_autopilot_snapshot(build_growth_autopilot_snapshot(period))


def build_owner_autopilot_report(staff_id: int, period: str = "week") -> str:
    """Private owner projection only; never probes or authorizes spending."""
    from services.growth_funding_requests import _actor
    from services import growth_yandex_balance as balance, growth_funding_warnings as warnings
    from services.growth_yandex_campaigns import CampaignBlocked
    _actor(staff_id)
    snapshot = build_growth_autopilot_snapshot(period)
    funding = {"state": "NOT_OBSERVED"}
    try:
        adapter = balance._adapter()
        identity = balance.read_direct_account_identity(staff_id, adapter.account)
        if identity["state"] in {"RECENT_ACCOUNT_IDENTITY", "HISTORICAL_ACCOUNT_IDENTITY"}:
            observed = balance.read_direct_balance_snapshot(staff_id)
            if balance.read_direct_account_identity(staff_id, adapter.account) == identity:
                balance._reauthorize(staff_id, adapter)
                funding = observed
                if funding.get("state") == "HISTORICAL_OBSERVATION":
                    warning = warnings.read_warning_policy(staff_id).get("warning")
                    if warning is not None:
                        funding = {**funding, "warning": {"as_of": warning["as_of"]}}
                balance._reauthorize(staff_id, adapter)
    except (CampaignBlocked, ValueError, PermissionError):
        funding = {"state": "NOT_OBSERVED"}
    except (sqlite3.Error, OSError):
        funding = {"state": "NOT_OBSERVED"}
    from services.growth_apply_gateway import GrowthApplyGatewayUnavailable, build_apply_gateway_report
    try:
        execution_report = build_apply_gateway_report()
    except GrowthApplyGatewayUnavailable:
        execution_report = "История рекламных операций недоступна."
    except sqlite3.Error:
        execution_report = "История рекламных операций недоступна."
    except OSError:
        execution_report = "История рекламных операций недоступна."
    _actor(staff_id)
    snapshot["owner_funding"] = funding
    return _render_autopilot_snapshot(snapshot) + "\n\n" + execution_report


def _render_autopilot_snapshot(snapshot: dict[str, Any]) -> str:
    base = format_growth_autopilot_report(snapshot)
    creative_lines = format_creative_diagnostics(dict(snapshot.get("creative_diagnostics") or {}))
    from services.funnel_analytics import format_direct_entry_breakdown

    return base + "\n\n" + "\n".join(creative_lines) + "\n\n" + "\n".join(
        format_verified_acquisition_cohorts(dict(snapshot.get("verified_acquisition") or {}))) + "\n\n" + "\n".join(
        format_cross_platform_attribution(snapshot["cross_platform_attribution"])) + "\n\n" + format_direct_entry_breakdown(snapshot["direct_entry"])


def build_growth_action_inbox_view(period: str = "today") -> tuple[str, list[dict[str, Any]]]:
    snapshot = build_growth_autopilot_snapshot(period)
    cards = build_growth_action_cards(list(snapshot.get("recommendations") or []))
    text = format_growth_action_inbox(cards, period=str(snapshot.get("period") or normalize_period(period)))
    return text, cards[:10]


def build_growth_action_inbox_report(period: str = "today") -> str:
    return build_growth_action_inbox_view(period)[0]


def build_growth_action_card_report(period: str = "today", card_id: str | None = None) -> str:
    snapshot = build_growth_autopilot_snapshot(period)
    period_value = str(snapshot.get("period") or normalize_period(period))
    cards = build_growth_action_cards(list(snapshot.get("recommendations") or []))
    return format_growth_action_card(find_growth_action_card(cards, card_id), period=period_value)


def _require_provider_report(staff_id: int) -> bool:
    from services.admin import is_superadmin, staff_roles
    from services.admin_permissions import admin_callback_allowed, get_allowed_perms

    owner = is_superadmin(staff_id)
    if not admin_callback_allowed(
        callback_data="admin:growth:autopilot",
        roles=staff_roles(staff_id),
        is_superadmin=owner,
        allowed_perms=None if owner else get_allowed_perms(staff_id),
    ):
        raise PermissionError("Нет доступа к рекламным отчётам.")
    return owner


def list_provider_report_campaigns(*, staff_id: int, offset: int = 0) -> tuple[list[tuple[int, str]], bool]:
    from services.growth_yandex_campaigns import YandexCampaigns

    scope = _require_provider_report(staff_id)
    if type(offset) is not int or not 0 <= offset < 10000 or offset % 8:
        raise ValueError("Некорректная страница списка кампаний.")
    cabinet = YandexCampaigns.from_env()
    choices = cabinet.campaign_choices(offset)
    _check_report_scope(staff_id, scope, cabinet)
    return choices


def _check_report_scope(staff_id: int, owner: bool, cabinet: Any) -> None:
    from services.growth_yandex_campaigns import CampaignBlocked, YandexCampaigns

    if _require_provider_report(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки. Откройте отчёт заново.")
    if YandexCampaigns.from_env() != cabinet:
        raise CampaignBlocked("Кабинет изменился во время проверки. Откройте отчёт заново.")


def _provider_link_report(cabinet: Any, campaign_id: int, since: Any, until: Any) -> list[str]:
    """First-party opt-in receipts only; current ad binding is confirmed by provider readback."""
    from zoneinfo import ZoneInfo
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    try:
        link = cabinet.observed_measurement_link(campaign_id)
    except (CampaignBlocked, CampaignUnconfirmed):
        link = None
    if not link:
        return ["Учёт переходов по ссылке этой кампании не подтверждён."]
    zone = ZoneInfo("Europe/Moscow")
    start = datetime.combine(since, datetime.min.time(), zone).astimezone(timezone.utc)
    end = datetime.combine(until + timedelta(days=1), datetime.min.time(), zone).astimezone(timezone.utc)
    try:
        created = datetime.fromisoformat(link["created_at"])
        if created.tzinfo is None:
            raise ValueError
        start = max(start, created)
    except (TypeError, ValueError):
        return ["Дата привязки ссылки не подтверждена; учёт не сопоставим с периодом."]
    if start >= end:
        return ["Ссылка этой кампании создана после выбранного периода."]
    cohort = _verified_acquisition_snapshot("all", start_utc=start, end_utc=end, link=link)
    if not cohort["complete"]:
        if cohort.get("bridge_pending_choices"):
            return ["Ещё не обработаны события переходов по ссылке. Обновите отчёт после фоновой сверки; не используйте для оптимизации."]
        return ["Учёт переходов по ссылке: доказательства неполны; не использовать для оптимизации."]
    return [
        f"Добровольный учёт по ссылке кампании (МСК, с {start.astimezone(zone):%d.%m %H:%M}):",
        f"Выбрали канал: {cohort['choices']}; вошли в бот: {cohort['starts']}; "
        f"открыли тариф: {cohort['tariff_open']}; оплатили: {cohort['paid']}.",
        f"Из них с YooKassa (RUB): {cohort['paid_yookassa']}; со Stars (XTR): {cohort['paid_stars']}; "
        f"отказов после входа: {cohort['withdrawn']}. Один переход может иметь оба способа оплаты.",
        "Это переходы с согласием, а не все клики Директа. Результаты входов учтены на момент отчёта. "
        "Ссылка может быть переслана. Не подтверждает рекламный источник каждого платежа; "
        "данные не передаются Директу.",
    ]


def build_provider_configuration_review(*, staff_id: int, campaign_id: int) -> str:
    """Owner can inspect the live supported configuration and local moderation drift.

    Compare two provider reads and the same approved/verified local evidence;
    observation neither grants approval nor changes campaign state or money.
    """
    from services.growth_apply_gateway import reviewed_moderation_rows, _check_moderation_prices, verified_moderation_receipt
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed, YandexCampaigns, targeting_summary
    from services.growth_autopilot_core import money_rub_from_minor
    from services.practice_package_prices import price_snapshot

    owner = _require_provider_report(staff_id)
    cabinet = YandexCampaigns.from_env()
    cabinet.require_target(campaign_id)
    baseline = reviewed_moderation_rows(cabinet.account, campaign_id)
    price_revision = price_snapshot()
    observed = cabinet.observed_configuration(campaign_id)
    _check_report_scope(staff_id, owner, cabinet)
    if cabinet.observed_configuration(campaign_id) != observed:
        raise CampaignUnconfirmed("Настройки изменились во время чтения. Откройте сверку заново.")
    _check_report_scope(staff_id, owner, cabinet)
    if reviewed_moderation_rows(cabinet.account, campaign_id) != baseline:
        raise CampaignUnconfirmed("История модерации изменилась во время чтения. Откройте сверку заново.")

    def plain(value: Any) -> str:
        return str(value).translate(str.maketrans("<>&", "‹›＆"))

    state = {"ON": "активна", "OFF": "выключена", "SUSPENDED": "остановлена"}
    network = observed.get("placement") == "network"
    lines = [f"🔎 Директ · текущая конфигурация #{campaign_id}",
             f"Кампания: {state[observed['campaign_state']]}; объявление: {state[observed['ad_state']]}.",
             "Объявление принято модерацией; статус не доказывает фактические показы.",
             f"Размещение: {'РСЯ (без Поиска и Карт)' if network else 'Поиск (без РСЯ)'}.",
             f"Недельный лимит стратегии: {money_rub_from_minor(observed['weekly_budget_minor'])} без НДС.",
             f"{'Максимум за клик' if network else 'Ставка ручной фразы'}: {money_rub_from_minor(observed['bid_minor'])}.",
             f"Регион: ID {observed['region_id']}; фраза: {plain(observed['keyword'])}.",
             targeting_summary(observed), "", f"Заголовок: {plain(observed['ad_title'])}",
             f"Текст: {plain(observed['ad_text'])}", f"Посадочная: {plain(observed['landing_url'])}",
             "Изображение: " + ("прикреплено" if observed['image_hash'] != 'none' else "нет"),
             "Видео: " + ("нет" if 'video_creative_id' not in observed else
                          "принято" if observed.get('video_status') == 'ACCEPTED' else "прикреплено, приём не подтверждён"), ""]
    # Exact presence of each field is part of the approval evidence. A current
    # extra video/placement must not disappear merely because it was absent in
    # the previous request. Weekly budget may legitimately change afterwards.
    fields = {"ad_id": "объявление", "group_id": "группа", "keyword_id": "условие показа", "region_id": "регион",
              "keyword": "ключевая фраза", "bid_minor": "ставка", "placement": "размещение",
              "bid_ceiling_minor": "максимум за клик", "targeting": "автотаргетинг/сегменты",
              "ad_title": "заголовок", "ad_text": "текст", "landing_url": "посадочная",
              "image_hash": "изображение", "video_creative_id": "видео", "weekly_budget_minor": "недельный лимит"}
    bound = verified_moderation_receipt(baseline[0], cabinet.account, campaign_id) if baseline is not None and len(baseline) == 1 else None
    approved = bound[0] if bound else None
    if approved is None:
        lines.append("Локальная сверка: нет единственной полной подтверждённой заявки на модерацию. Совпадение не доказано.")
    else:
        different = [label for key, label in fields.items()
                     if type(approved.get(key)) is not type(observed.get(key)) or approved.get(key) != observed.get(key)]
        if different:
            lines.append("Отличается от сохранённой заявки: " + ", ".join(different) + ". Проверьте согласованные изменения в кабинете.")
        else:
            lines.append("Материалы и условия совпали с сохранённой заявкой на модерацию (на момент чтения).")
        if approved['ad_id'] == observed['ad_id']:
            try:
                _check_moderation_prices(cabinet.account, campaign_id, observed['ad_id'], observed)
            except CampaignBlocked as exc:
                lines.append("Проверка локальных материалов: " + str(exc))
    _check_report_scope(staff_id, owner, cabinet)
    if reviewed_moderation_rows(cabinet.account, campaign_id) != baseline:
        raise CampaignUnconfirmed("История модерации изменилась во время чтения. Откройте сверку заново.")
    if price_snapshot() != price_revision:
        raise CampaignUnconfirmed("Тарифы изменились во время сверки. Откройте её заново.")
    _check_report_scope(staff_id, owner, cabinet)
    lines.append("Только чтение. Не является разрешением на запуск, оценкой аудитории или гарантией расходов. Ничего не изменено.")
    return "\n".join(lines)


def build_provider_campaign_report(*, staff_id: int, campaign_id: int | None = None, days: int = 7) -> str:
    """A fresh provider result, separate from Growth's manually entered ad-spend figures."""
    from zoneinfo import ZoneInfo

    from services.growth_yandex_campaigns import CampaignBlocked, CampaignSelectionRequired, YandexCampaigns

    scope = _require_provider_report(staff_id)
    if type(days) is not int or days not in {1, 7, 30}:
        raise CampaignBlocked("Выберите 1, 7 или 30 завершённых дней.")
    today = _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date()
    since, until = today - timedelta(days=days), today - timedelta(days=1)
    cabinet = YandexCampaigns.from_env()
    if campaign_id is None:
        if len(cabinet.allowed_ids) != 1:
            raise CampaignSelectionRequired("Выберите кампанию.")
        campaign_id, = cabinet.allowed_ids
    report = cabinet.results(campaign_id, since, until)
    _check_report_scope(staff_id, scope, cabinet)
    link_report = _provider_link_report(cabinet, campaign_id, since, until)
    _check_report_scope(staff_id, scope, cabinet)
    if not report["row_count"]:
        return (f"Яндекс Директ · кампания #{campaign_id}\n"
                f"Период (МСК): {since} — {until}\n"
                "В отчёте нет строк. Расходы, показы и клики не подтверждены.\n" + "\n".join(link_report))
    spend_minor = int(report["spend_minor"])
    spend = f"{spend_minor // 100}.{spend_minor % 100:02d}"
    state = {"OFF": "выключена", "ON": "активна (это не подтверждает показы)",
             "SUSPENDED": "остановлена", "ENDED": "завершена", "ARCHIVED": "в архиве"}
    moderation = {"DRAFT": "черновик", "MODERATION": "на модерации",
                  "ACCEPTED": "есть принятые объявления", "REJECTED": "отклонена"}
    return "\n".join((
        f"Яндекс Директ · кампания #{campaign_id}", f"Период (МСК): {since} — {until}",
        f"Кампания: {state.get(str(report['state']), 'статус неизвестен')}",
        f"Модерация: {moderation.get(str(report['moderation']), 'статус неизвестен')}",
        f"Расход по отчёту с НДС и с учётом абонемента: {spend} ₽",
        f"Показы: {report['impressions']}", f"Клики: {report['clicks']}",
        "", "Источник: отчёт рекламного кабинета, не оценка по рекламным ссылкам.",
        "", *link_report,
    ))



def _provider_link_review(cabinet: Any, *, staff_id: int, owner: bool, campaign_id: int,
                          periods: tuple[tuple[Any, Any], ...]) -> list[str]:
    """Compare exact consented link cohorts, never imply provider-attributed sales."""
    import re
    from datetime import time
    from os import getenv
    from zoneinfo import ZoneInfo
    from services.admin_ad_links import build_click_tracking_url, manual_tracking_link, resolve_ad_link_payload
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignUnconfirmed

    bound = cabinet.registered_measurement_link(campaign_id)
    configured = bound["tracking_url"] if bound else getenv("GROWTH_YANDEX_LANDING_URL", "").strip()
    match = re.fullmatch(r"https://(?:www[.])?metrotherapy[.]ru/pay/r/(ad_[1-9][0-9]{0,17})", configured)
    if not match:
        return ["Для сопоставления переходов нужна собственная зарегистрированная ссылка /pay/r/ad_…."]
    payload = match[1]

    def read_attribution() -> dict[str, str] | None:
        # Legacy manual links remain usable, but they cannot borrow the
        # exact account/campaign scope of a registered provider link.
        try:
            if bound:
                if cabinet.registered_measurement_link(campaign_id) != bound:
                    raise CampaignBlocked("Привязка кампании изменилась во время проверки.")
            elif not manual_tracking_link(payload):
                return None
            return resolve_ad_link_payload(payload)
        except (OSError, sqlite3.Error):
            return None
        except RuntimeError as exc:
            raise CampaignBlocked("Реестр рекламных ссылок недоступен. Откройте отчёт заново.") from exc

    attribution = read_attribution()
    _check_report_scope(staff_id, owner, cabinet)
    if not attribution or build_click_tracking_url(payload) != configured:
        return ["Посадочная ссылка не подтверждена в реестре Метротерапии. Переходы не сопоставлены."]
    try:
        observed = cabinet.report_landing_url(campaign_id)
    except (CampaignBlocked, CampaignUnconfirmed):
        _check_report_scope(staff_id, owner, cabinet)
        return ["Не удалось прочитать единственное принятое объявление. Переходы не сопоставлены."]
    _check_report_scope(staff_id, owner, cabinet)
    if observed != configured:
        return ["Текущая ссылка объявления отличается от зарегистрированной. Переходы не сопоставлены."]
    moscow = ZoneInfo("Europe/Moscow")
    cohorts = []
    for since, until in periods:
        start = datetime.combine(since, time.min, tzinfo=moscow).astimezone(timezone.utc)
        end = datetime.combine(until + timedelta(days=1), time.min, tzinfo=moscow).astimezone(timezone.utc)
        if bound:
            created = datetime.fromisoformat(bound["created_at"])
            if created.tzinfo is None:
                raise CampaignBlocked("Дата привязки ссылки не подтверждена.")
            start = max(start, created)
        cohorts.append(_verified_acquisition_window(start=start.isoformat(), end=end.isoformat(),
                                                    tracking_payload=payload, attribution=attribution))
    _check_report_scope(staff_id, owner, cabinet)
    current_configured = (cabinet.registered_measurement_link(campaign_id) or {}).get("tracking_url") if bound else getenv("GROWTH_YANDEX_LANDING_URL", "").strip()
    if (current_configured != configured
            or build_click_tracking_url(payload) != configured
            or read_attribution() != attribution
            or cabinet.report_landing_url(campaign_id) != configured):
        raise CampaignBlocked("Посадочная ссылка изменилась во время проверки. Откройте отчёт заново.")
    _check_report_scope(staff_id, owner, cabinet)
    lines = ["", "Подтверждённые переходы по текущей посадочной ссылке (с согласием):"]
    if not all(row["complete"] for row in cohorts):
        return [*lines, "Данные неполны или превышен лимит проверки. Выводы о переходах не формируются."]
    for label, row in zip(("Ранее", "Сейчас"), cohorts, strict=True):
        lines.append(f"{label}: выбор мессенджера {row['choices']}, вход {row['starts']}, демо {row['demo_ack']}, "
                     f"тарифы {row['tariff_open']}, переходы с оплатой {row['paid']} (по дате выбора).")
        lines.append(f"  YooKassa (RUB): {row['paid_yookassa']}; Stars (XTR): {row['paid_stars']}; "
                     f"отказы/неоднозначный статус согласия: {row['withdrawn']}.")
    latest = cohorts[-1]
    mature = [item for item in latest["items"] if item["mature_choices"]]
    choices = sum(item["mature_choices"] for item in mature)
    starts = sum(item["mature_starts"] for item in mature)
    if choices >= 20 and starts * 100 < choices * 35:
        lines.append("Сигнал: менее 35% зрелых переходов дошли до входа. Проверьте запуск мессенджеров, а не повышайте бюджет.")
    elif not choices:
        lines.append("Нет зрелых переходов. Отсутствие согласий не означает нулевую эффективность.")
    lines.append("Это когорта ссылки, а не доказанная атрибуция кампании: ссылка может использоваться вне Директа "
                 "и меняться со временем. Оплаты учитываются к моменту отчёта, а не как выручка периода. CAC и ROMI не рассчитаны.")
    return lines


def build_provider_campaign_review(*, staff_id: int, campaign_id: int | None, days: int) -> tuple[str, int | None]:
    """Two equal, completed Direct report periods; only a human-review proposal."""
    from zoneinfo import ZoneInfo
    from services.growth_yandex_campaigns import CampaignBlocked, CampaignSelectionRequired, YandexCampaigns

    owner = _require_provider_report(staff_id)
    if type(days) is not int or days not in {7, 30}:
        raise CampaignBlocked("Выберите 7 или 30 завершённых дней.")
    cabinet = YandexCampaigns.from_env()
    if campaign_id is None:
        if len(cabinet.allowed_ids) != 1:
            raise CampaignSelectionRequired("Выберите кампанию.")
        campaign_id, = cabinet.allowed_ids
    today = _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date()
    since, until = today - timedelta(days=days), today - timedelta(days=1)
    previous_since, previous_until = since - timedelta(days=days), since - timedelta(days=1)
    current = cabinet.results(campaign_id, since, until)
    _check_report_scope(staff_id, owner, cabinet)
    previous = cabinet.results(campaign_id, previous_since, previous_until)
    _check_report_scope(staff_id, owner, cabinet)
    lines = [f"Сравнение кампании Директа #{campaign_id}", f"МСК: {previous_since} — {previous_until} / {since} — {until}."]
    if not current["row_count"] or not previous["row_count"]:
        return "\n".join([*lines, "В одном из периодов нет подтверждённых строк. Выводы об эффективности и заявка на остановку не предлагаются."]), None
    def metrics(row: dict[str, Any]) -> str:
        from services.growth_autopilot_core import money_rub_from_minor
        impressions, clicks, spent = int(row["impressions"]), int(row["clicks"]), int(row["spend_minor"])
        ctr = f"{100 * clicks / impressions:.2f}%" if impressions else "нет данных"
        cpc = money_rub_from_minor(round(spent / clicks)) if clicks else "нет данных"
        return f"расход {money_rub_from_minor(spent)}, показы {impressions}, клики {clicks}, CTR {ctr}, CPC {cpc}."
    lines.extend(["Ранее: " + metrics(previous), "Сейчас: " + metrics(current)])
    # Conservative heuristic, not a significance test or proof of conversion.
    comparable = (min(int(current["impressions"]), int(previous["impressions"])) >= 100
                  and int(previous["clicks"]) >= 20 and int(previous["spend_minor"]) > 0
                  and (current["state"], current["moderation"]) == (previous["state"], previous["moderation"]))
    deterioration = (comparable and int(current["spend_minor"]) * 4 >= int(previous["spend_minor"]) * 5
                     and int(current["clicks"]) * 4 <= int(previous["clicks"]) * 3)
    if deterioration:
        lines.append("Сигнал для проверки: расход вырос не менее чем на 25%, а кликов стало не менее чем на 25% меньше. Проверьте объявление и посадочную страницу.")
    elif comparable:
        lines.append("Выраженное ухудшение по этому правилу не подтверждено. Повышать бюджет по этому сравнению нельзя.")
    else:
        lines.append("Недостаточно сопоставимых данных или изменился статус кампании. Продолжайте наблюдение.")
    lines.append("Это сравнение кликов, не доказательство продаж или ROMI. Данные могут уточняться. Бюджет и показы не менялись.")
    lines.extend(_provider_link_review(cabinet, staff_id=staff_id, owner=owner, campaign_id=campaign_id,
                                       periods=((previous_since, previous_until), (since, until))))
    return "\n".join(lines), campaign_id if deterioration and current["state"] == "ON" else None


def build_provider_monthly_spend_report(*, staff_id: int) -> tuple[str, bool]:
    """Observe the calendar month, without treating delayed reporting as a spending cap."""
    from os import getenv
    from zoneinfo import ZoneInfo

    from services.growth_yandex_campaigns import CampaignBlocked, YandexCampaigns, bounded_int, monthly_spend_envelope

    account_scope = _require_provider_report(staff_id)
    today = _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date()
    # Only the owner sees the same account-wide period as the write guard.
    # Delegated viewers keep the configured campaign scope and completed days.
    since, until = today.replace(day=1), today if account_scope else today - timedelta(days=1)
    if since > until:
        return "Яндекс Директ · с начала месяца\nВ текущем месяце ещё нет завершённых дней по МСК.", False
    cabinet = YandexCampaigns.from_env()
    raw_limit = getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip()
    if account_scope:
        amounts, expected, weekly = cabinet.monthly_spend_overview(since, until)
    else:
        amounts, expected = cabinet.monthly_spend(since, until, account_scope=False)
        weekly = None
    _check_report_scope(staff_id, account_scope, cabinet)
    if (getenv("GROWTH_YANDEX_MONTHLY_MONITOR_MINOR", "").strip() != raw_limit
            or _utc_now().astimezone(ZoneInfo("Europe/Moscow")).date() != today):
        raise CampaignBlocked("Порог или период изменился. Откройте отчёт заново.")
    try:
        threshold = bounded_int(raw_limit) if raw_limit else None
    except CampaignBlocked:
        threshold = None

    def money(minor: int) -> str:
        rubles, kopecks = divmod(minor, 100)
        return f"{rubles}.{kopecks:02d} ₽"

    confirmed = sum(amounts.values())
    complete = bool(expected) and set(amounts) == set(expected)
    scope = "Кабинет целиком, включая архивные кампании." if account_scope else "Это не весь кабинет."
    lines = ["Яндекс Директ · с начала месяца", f"Период (МСК): {since} — {until}",
             f"Кампании со строками: {len(amounts)} из {len(expected)}. {scope}"]
    if amounts:
        display = "Расход по отчёту" if complete else "Только подтверждённая часть расходов"
        lines.append(f"{display} с НДС и с учётом абонемента: {money(confirmed)}.")
    else:
        lines.append("Расход не подтверждён: в отчёте нет строк.")
    envelope = monthly_spend_envelope(today=today, spent_minor=confirmed, other_net_weekly_minor=weekly) if weekly is not None else None
    if account_scope:
        if envelope is None:
            lines.append("Будущие расходы не подтверждены: не удалось проверить все активные недельные лимиты.")
        else:
            lines.append(f"Недельный резерв с НДС (22%): {money(envelope.gross_weekly_minor)}.")
            if complete:
                lines.append(f"Расход и резерв до конца месяца ({envelope.weeks_remaining} нед.): {money(envelope.current_month_minor)}.")
            lines.append(f"Резерв на будущий месяц с 6 неполными/полными неделями: {money(envelope.future_month_minor)}.")
    risk = threshold is not None and (confirmed >= threshold or (envelope is not None and envelope.required_minor > threshold))
    if threshold is not None:
        lines.append(f"Порог наблюдения: {money(threshold)}.")
        if confirmed >= threshold:
            lines.append("Подтверждённый расход достиг порога. Сверьте кабинет и рассмотрите остановку активных кампаний.")
        elif risk:
            lines.append("Месячного порога не хватает на текущие недельные лимиты. Проверьте и при необходимости остановите кампании.")
        elif not complete:
            lines.append("Нельзя определить, достигнут ли порог: данные неполные.")
        elif account_scope and envelope is None:
            lines.append("Текущий расход ниже порога, но будущий резерв не подтверждён. Повышение расходов будет заблокировано без полной проверки.")
        elif account_scope:
            lines.append("По отчёту и рассчитанному резерву порог не превышен. Перед повышением расходов бот повторно сверит весь кабинет.")
        else:
            lines.append("По выбранным кампаниям порог не достигнут. Перед повышением расходов бот отдельно проверит весь кабинет.")
    elif raw_limit:
        lines.append("Порог наблюдения задан некорректно. Запуск, возобновление и повышение расходов через бот заблокированы.")
    else:
        lines.append("Порог наблюдения не настроен. Запуск, возобновление и повышение расходов через бот заблокированы.")
    if account_scope:
        lines.append("Сегодняшние расходы могут поступить с задержкой. Это не остаток бюджета и не автоостановка.")
    else:
        lines.append("Сегодняшних и ещё не загруженных расходов здесь нет. Это не остаток бюджета и не автоостановка.")
    return "\n".join(lines), risk


# The existing engine_state owner holds a bounded last-cycle checkpoint, not a
# second event ledger. The scheduler never submits a paid operation.
_GROWTH_CYCLE_KEY = "growth:commercial_cycle:v1"


def _cycle_read() -> tuple[int, dict[str, Any]] | None:
    import json

    with db() as conn:
        row = conn.execute("SELECT value, updated_at FROM engine_state WHERE key=?", (_GROWTH_CYCLE_KEY,)).fetchone()
    if row is None:
        return None
    data = json.loads(row[0])
    if not isinstance(data, dict):
        raise ValueError("growth_cycle_checkpoint_invalid")
    return int(row[1]), data


def run_growth_cycle(*, now_utc: datetime | None = None) -> dict[str, Any]:
    """Collect and persist at most one aggregate diagnostic checkpoint per UTC hour.

    Repeated scheduler calls, process restarts and concurrent writers never
    dispatch or create an approval. A mutable period snapshot is observational,
    not proof of causal impact from any individual advertising change.
    """
    import json

    now = now_utc or _utc_now()
    if now.tzinfo is None or now.utcoffset() != timedelta(0):
        raise ValueError("growth_cycle_requires_utc")
    hour = int(now.timestamp()) // 3600 * 3600
    from services.growth_autopilot_policy import read_policy
    mode = read_policy()
    disabled = {"hour_utc": datetime.fromtimestamp(hour, timezone.utc).isoformat(),
                "mode": "off", "dispatch_allowed": False,"recommendation_kinds": [],
                "recommendation_policy": mode}
    if not mode["available"] or mode["mode"] == "OFF":
        return disabled
    existing = _cycle_read()
    if (existing is not None and existing[0] >= hour
            and existing[1].get("recommendation_policy", {"available":True,"mode":"RECOMMEND","version":0}) == mode):
        latest = read_policy()
        if latest == mode:
            return existing[1]
        return {**disabled, "recommendation_policy": latest}
    snapshot = build_growth_autopilot_snapshot("week")
    from services.growth_apply_gateway import GrowthApplyGatewayUnavailable, apply_gateway_snapshot

    try:
        gateway = apply_gateway_snapshot(limit=100)
        states = dict(gateway.get("counts") or {})
        attempts = {}
        for row in gateway.get("latest") or []:
            status = str(row.get("execution_status") or "not_attempted")
            attempts[status] = attempts.get(status, 0) + 1
        execution_counts = gateway.get("execution_counts")
        valid_counts = isinstance(execution_counts, dict) and all(
            key in {"verified", "blocked", "unknown", "claimed"} and type(value) is int and value >= 0
            for key, value in execution_counts.items())
        if not valid_counts:
            execution_counts = None
        backlog_open = any(row.get("execution_status") in {"unknown", "claimed"} for row in gateway.get("reconciliation", ()))
        gateway_available = gateway.get("ok") is True and execution_counts is not None
    except (GrowthApplyGatewayUnavailable, ValueError):
        gateway_available, states, attempts, execution_counts, backlog_open = False, {}, {}, None, False
    except (sqlite3.Error, OSError):
        gateway_available, states, attempts, execution_counts, backlog_open = False, {}, {}, None, False
    payments = snapshot["payments"]
    acquisition = snapshot["verified_acquisition"]
    quality = snapshot["data_quality"]
    reasons = ["autonomous_execution_not_authorized"]
    if acquisition.get("complete") is not True:
        reasons.append("acquisition_evidence_incomplete")
    if payments.get("evidence_available") is not True or safe_int(payments.get("unverified_count")) or safe_int(payments.get("refund_review_count")):
        reasons.append("payment_evidence_incomplete")
    if safe_int(snapshot["access_alerts"].get("count")):
        reasons.append("payment_access_review_required")
    if not gateway_available:
        reasons.append("gateway_unavailable")
    if backlog_open or (execution_counts or {}).get("unknown") or (execution_counts or {}).get("claimed") or attempts.get("unknown") or attempts.get("claimed"):
        reasons.append("previous_action_requires_reconciliation")
    # Manual link labels cannot establish cost or a matched cohort. Only
    # the existing payment evidence projection can mark these facts complete.
    economics = payments.get("commercial_economics") or {}
    rub = (economics.get("currencies") or {}).get("RUB") or {}
    required_costs = ("ad_spend_minor", "provider_fees_minor", "cost_minor")
    if (economics.get("evidence_available") is not True or economics.get("missing_inputs") != []
            or any(type(rub.get(key)) is not int or rub[key] < 0 for key in required_costs)
            or type(rub.get("profit_minor")) is not int):
        reasons.append("matched_cost_and_profit_evidence_required")
    budget_state = (snapshot.get("budget_readiness") or {}).get("state", "POLICY_UNAVAILABLE")
    if budget_state != "LOCAL_HEADROOM":
        reasons.append("advertising_budget_readback_required")
    data_complete = not any(reason in reasons for reason in (
        "acquisition_evidence_incomplete", "payment_evidence_incomplete",
        "payment_access_review_required", "gateway_unavailable", "previous_action_requires_reconciliation",
        "matched_cost_and_profit_evidence_required", "advertising_budget_readback_required"))
    result = {
        "hour_utc": datetime.fromtimestamp(hour, timezone.utc).isoformat(),
        "period": "week", "mode": "observe", "dispatch_allowed": False,
        "data_complete": data_complete, "confidence": str(quality.get("confidence") or "low"),
        "blockers": reasons,
        "recommendation_kinds": sorted({str(r.get("kind")) for r in snapshot["recommendations"] if r.get("kind")}),
        "verified_choices": safe_int(acquisition.get("choices")) if acquisition.get("complete") is True else None,
        "verified_starts": safe_int(acquisition.get("starts")) if acquisition.get("complete") is True else None,
        "verified_paid": safe_int(acquisition.get("paid")) if acquisition.get("complete") is True else None,
        "gateway_review_counts": states, "latest_execution_counts": attempts, "all_execution_counts": execution_counts,
        "previous_cycle_hour_utc": existing[1].get("hour_utc") if existing else None,
    }
    result["recommendation_policy"] = mode
    if mode["mode"] != "RECOMMEND":
        result["recommendation_kinds"] = []
    encoded = json.dumps(result, sort_keys=True, ensure_ascii=False)
    with db() as conn:
        if read_policy(conn=conn) != mode:
            return disabled
        conn.execute(
            "INSERT INTO engine_state(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at "
            "WHERE engine_state.updated_at < excluded.updated_at",
            (_GROWTH_CYCLE_KEY, encoded, hour),
        )
    persisted = _cycle_read()
    if persisted is None:
        raise RuntimeError("growth_cycle_checkpoint_missing")
    latest = read_policy()
    if latest != mode or persisted[1].get("recommendation_policy", {"available":True,"mode":"RECOMMEND","version":0}) != mode:
        return {**disabled, "recommendation_policy":latest, "mode":"off" if latest["mode"]=="OFF" else "observe"}
    return persisted[1]


def build_growth_cycle_report() -> str:
    """Render the stored cycle checkpoint; the button itself issues no writes."""
    try:
        item = _cycle_read()
    except (sqlite3.Error, OSError, ValueError):
        item = None
    from services.growth_autopilot_policy import read_policy
    mode=read_policy()
    lines = ["🔄 Коммерческий цикл", "Режим: наблюдение. Автономные расходы и postbacks выключены.",
             "Рекомендации: "+mode["mode"]+". /adfunding autopilot-mode"]
    if (not mode["available"] or mode["mode"] == "OFF" or item is None or
            item[1].get("recommendation_policy", {"available":True,"mode":"RECOMMEND","version":0}) != mode):
        return "\n".join((*lines, "Подтверждённый фоновый снимок пока отсутствует."))
    cycle = item[1]
    labels = {
        "autonomous_execution_not_authorized": "автономное исполнение не разрешено",
        "acquisition_evidence_incomplete": "рекламная когорта не подтверждена полностью",
        "payment_evidence_incomplete": "финансовые данные требуют сверки",
        "payment_access_review_required": "требуется проверка выдачи после оплаты",
        "gateway_unavailable": "не удалось прочитать Guarded Apply",
        "previous_action_requires_reconciliation": "предыдущая операция требует сверки",
        "matched_cost_and_profit_evidence_required": "нужны сопоставленные расходы, себестоимость и подтверждённые покупки",
        "advertising_budget_readback_required": "локальный доступный рекламный лимит не подтверждён; сверить бюджет/резервы",
    }
    def shown(value: Any) -> str:
        return str(value) if type(value) is int else "не подтверждено"
    lines.extend((f"Последний снимок UTC: {cycle['hour_utc']}",
                  f"Предыдущий: {cycle.get('previous_cycle_hour_utc') or 'не было'}",
                  f"Подтверждённые выборы / входы / оплаты: {shown(cycle.get('verified_choices'))} / {shown(cycle.get('verified_starts'))} / {shown(cycle.get('verified_paid'))}",
                  f"Рекомендаций: {len(cycle.get('recommendation_kinds') or [])}",
                  f"Согласования: {cycle.get('gateway_review_counts') or {}}",
                  f"Недавние попытки исполнения (до 100): {cycle.get('latest_execution_counts') or {}}",
                  "Все попытки исполнения: " + (str(cycle["all_execution_counts"]) if isinstance(cycle.get("all_execution_counts"), dict) else "не подтверждено"),
                  "Блокеры автономного действия:"))
    lines.extend("• " + labels.get(code, "неизвестный блокер") for code in cycle.get("blockers", ()))
    lines.append("Согласование, попытка и подтверждённый результат — разные стадии. Эффект рекламы ещё не доказан.")
    return "\n".join(lines)


def build_provider_depletion_forecast(*, staff_id: int, expected_monitor: str | None = None,
                                      extra_authorize: Any = None) -> dict[str, Any]:
    """Owner-scoped read and local warning evidence; no funding or ad writes."""
    from services.growth_yandex_balance import probe_direct_funding_evidence
    from services.growth_autopilot_core import direct_depletion_forecast

    evidence = probe_direct_funding_evidence(staff_id, extra_authorize=extra_authorize)
    forecast = {"state": evidence["reason"], "periods": [], "daily_rate_minor": None,
                "depletion_hours": None, "recommended_topup_minor": None, "weekly_commitments_minor": None}
    if evidence["reason"] is None:
        forecast = direct_depletion_forecast(balance_minor=evidence["balance"]["amount_minor"],
            daily_spend_minor=evidence["daily_spend_minor"], weekly_commitments_minor=evidence["weekly_commitments_minor"],
            until=evidence["until"])
    from services.growth_funding_warnings import record_verified_forecast
    warning = record_verified_forecast(staff_id, evidence=evidence, forecast=forecast, expected_monitor=expected_monitor) if forecast["state"] == "SCENARIO" else "UNVERIFIED"
    return {"provider": "yandex_direct", "balance": evidence["balance"], "forecast": forecast, "warning": warning,
            "as_of": evidence.get("as_of"), "campaigns_total": evidence.get("campaigns_total"),
            "financial_write_authorized": False, "estimated_only": True}
