from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TYPE_CHECKING

from services.db import db, tx
from services.growth_conversion_event_bridge_core import (
    map_event_to_conversion,
    bounded_start_attribution,
    canonical_evidence_time,
    parse_event_meta,
    supported_event_names,
)
from services.growth_conversion_hub import enqueue_conversion_dry_run_tx
from services.migrations._helpers import table_exists

if TYPE_CHECKING:
    from services.growth_unit_economics import VerifiedReceiptMoney

log = logging.getLogger(__name__)

# Keep the existing owner/cursor as diagnostics, not the queue authority.
# Per-event markers are the atomic proof; all legacy supported events replay
# through the stable conversion keys without trusting the old high-water mark.
BRIDGE_NAME = "events_to_growth_conversions_v2"


class GrowthBridgeUnavailable(RuntimeError):
    """Expected optional-runtime unavailability, such as migrations not applied yet."""


@dataclass(frozen=True)
class EventBridgeResult:
    processed: int = 0
    inserted: int = 0
    duplicates: int = 0
    last_event_id: int = 0
    error: str = ""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _rowdict(row: Any | None) -> dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    if hasattr(row, "keys"):
        return {str(key): row[key] for key in row.keys()}
    return {}


def ensure_bridge_schema(conn: Any) -> None:
    if not table_exists(conn, "events"):
        raise GrowthBridgeUnavailable("events_schema_not_migrated")
    if not table_exists(conn, "growth_conversion_outbox"):
        raise GrowthBridgeUnavailable("growth_conversion_outbox_schema_not_migrated")
    if not table_exists(conn, "growth_conversion_bridge_state"):
        raise GrowthBridgeUnavailable("growth_conversion_bridge_state_schema_not_migrated")
    if "growth_conversion_processed" not in {str(r[1]) for r in conn.execute("PRAGMA table_info(events)").fetchall()}:
        raise GrowthBridgeUnavailable("growth_conversion_bridge_event_marker_schema_not_migrated")


def _last_event_id(conn: Any) -> int:
    row = conn.execute(
        "SELECT last_event_id FROM growth_conversion_bridge_state WHERE bridge_name=? LIMIT 1",
        (BRIDGE_NAME,),
    ).fetchone()
    data = _rowdict(row)
    try:
        return max(0, int(data.get("last_event_id") or 0))
    except (TypeError, ValueError):
        return 0


def _event_selection(conn: Any) -> tuple[str, tuple[str, ...], str, str]:
    names = supported_event_names()
    columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    source_column = "source" if "source" in columns else "NULL AS source"
    correlation_column = "correlation_id" if "correlation_id" in columns else "NULL AS correlation_id"
    event_name = "COALESCE(NULLIF(name, ''), event, '')"
    if not {"source", "correlation_id"} <= columns:
        names = tuple(n for n in names if n != "funnel_start_command")
    placeholders = ",".join("?" for _ in names)
    selection = f"growth_conversion_processed=0 AND {event_name} IN ({placeholders})"
    if "funnel_start_command" in names:
        selection += (
            f" AND ({event_name} <> 'funnel_start_command' OR "
            "(source IN ('telegram','vk','max') AND correlation_id LIKE ?))"
        )
    parameters = (*names, "growth-measurement:%") if "funnel_start_command" in names else names
    return selection, parameters, source_column, correlation_column


def _event_rows(conn: Any, *, batch_size: int) -> list[dict[str, Any]]:
    selection, parameters, source_column, correlation_column = _event_selection(conn)
    rows = conn.execute(
        f"""
        SELECT id, user_id, name, event, created_at, ts, meta, {source_column}, {correlation_column}
        FROM events
        WHERE {selection}
        ORDER BY id ASC
        LIMIT ?
        """.strip(),
        (*parameters, int(batch_size)),
    ).fetchall()
    return [_rowdict(row) for row in rows]

def _latest_start_attribution(
    conn: Any, *, user_id: int, event_id: int, platform: str, occurred_at: Any,
) -> dict[str, Any]:
    from services.accounts.identity import is_known_retired_account_in_conn

    if int(user_id) <= 0 or is_known_retired_account_in_conn(conn, int(user_id)):
        return {}
    columns = {str(r[1]) for r in conn.execute("PRAGMA table_info(events)").fetchall()}
    source_column = "source" if "source" in columns else "NULL AS source"
    correlation_column = "correlation_id" if "correlation_id" in columns else "NULL AS correlation_id"
    row = _rowdict(conn.execute(
        f"""SELECT meta, {source_column}, {correlation_column}, created_at
        FROM events WHERE user_id=? AND id<=?
          AND COALESCE(NULLIF(name, ''), event, '') IN ('funnel_start_command','growth_measurement_withdrawn')
        ORDER BY id DESC LIMIT 1""", (int(user_id), int(event_id)),
    ).fetchone())
    return bounded_start_attribution(
        row.get("meta"), source=row.get("source"), correlation_id=row.get("correlation_id"),
        created_at=row.get("created_at"), platform=platform, observed_at=occurred_at,
    )


def _single_receipt_choice(conn: Any, receipt: str) -> dict[str, Any]:
    """One globally unique choice across both entry lanes, even before a start."""
    rows = conn.execute(
        "SELECT id,name,source,user_id,meta,created_at FROM events WHERE correlation_id=? "
        "AND name IN ('messenger_choice','growth_direct_consent') ORDER BY id LIMIT 2", (receipt,),
    ).fetchall()
    return dict(rows[0]) if len(rows) == 1 else {}


def _unique_entry_choice(conn: Any, row: dict[str, Any]) -> bool:
    """A syntactically valid start marker alone is not proof of acquisition."""
    receipt = row["correlation_id"]
    entry = parse_event_meta(row["meta"])
    direct = entry.get("entry_kind") == "direct_bot"
    choice_row = _single_receipt_choice(conn, receipt)
    if not choice_row:
        return False
    if direct:
        if (choice_row["name"] != "growth_direct_consent" or choice_row["source"] != row["source"]
                or choice_row["user_id"] != row["user_id"]):
            return False
    elif (choice_row["name"] != "messenger_choice" or choice_row["source"] != "growth_redirect"
          or choice_row["user_id"] != 0):
        return False
    starts = conn.execute(
        "SELECT id,user_id,source,meta,created_at FROM events WHERE correlation_id=? AND name='funnel_start_command' "
        "ORDER BY id LIMIT 2", (receipt,),
    ).fetchall()
    if len(starts) != 1:
        return False
    current = dict(starts[0])
    choice_at = canonical_evidence_time(choice_row["created_at"])
    start_at = canonical_evidence_time(current["created_at"])
    if (any(current[key] != row[key] for key in ("id","user_id","source","meta"))
            or current["source"] not in ("telegram","vk","max") or current["user_id"] <= 0
            or int(choice_row["id"]) >= int(current["id"])
            or choice_at is None or start_at is None or start_at < choice_at):
        return False
    choice = parse_event_meta(choice_row["meta"])
    return (choice.get("messenger") == row["source"] == entry.get("platform")
            and entry.get("entry_kind") == choice.get("entry_kind")
            and all(entry.get(key) and entry[key] == choice.get(key)
                    for key in ("source", "campaign", "creative", "payload", "measurement_scope"))
            and all(entry.get(key) == choice.get(key) for key in
                    ("ad_provider", "ad_placement", "destination_messenger", "campaign_id", "creative_id", "registered_link_id",
                     "experiment_id", "variant_id")))


def verified_registered_entry(conn: Any, entry: dict[str, Any]) -> dict[str, Any]:
    """Use the one canonical choice/start receipt and current registered link.

    This is only local evidence of the recorded entry. The caller still owns
    expiry/withdrawal and any subsequent action or payment verification.
    """
    from services.accounts.identity import is_known_retired_account_in_conn
    from services.admin_ad_links import resolve_ad_link_payload
    from services.growth_conversion_event_bridge_core import trusted_start_attribution

    platform, receipt = entry.get("source"), entry.get("correlation_id")
    proof = trusted_start_attribution(entry.get("meta"), source=platform, correlation_id=receipt)
    if (not proof.get("measurement_receipt") or is_known_retired_account_in_conn(conn, int(entry["user_id"]))
            or not _unique_entry_choice(conn, entry)):
        return {}
    meta = parse_event_meta(entry["meta"])
    registered = resolve_ad_link_payload(str(meta.get("payload") or ""), conn=conn)
    if (not registered or not meta.get("registered_link_id") or any(meta.get(key) != registered.get(key) for key in (
        "registered_link_id", "source", "campaign", "creative", "campaign_id", "creative_id", "ad_provider",
        "ad_placement", "experiment_id", "variant_id")) or registered.get("destination_messenger") not in (None, "", platform)):
        return {}
    return proof


def measured_entry_progress(conn: Any, entry: dict[str, Any], *, as_of: datetime,
                            require_start_projection: bool = True,
                            money: list[VerifiedReceiptMoney] | None = None) -> tuple[dict[str, datetime | None], bool, bool]:
    """Read the exact receipt's event and payment projections, not label counts.

    Only bridge-supported events before the next start/withdrawal are in scope.
    A later ordinary start is not a permanently pending bridge event. Missing
    or conflicting projections are incomplete, even if a marker was set.
    """
    from services.growth_conversion_hub import verified_payment_projection
    from services.growth_conversion_hub_core import normalize_attribution

    receipt = entry["correlation_id"]
    user_id = entry["user_id"]
    names = supported_event_names()
    placeholders = ",".join("?" for _ in names)
    event_rows = conn.execute(
        f"""SELECT id,user_id,name,event,created_at,ts,meta,source,correlation_id,growth_conversion_processed
            FROM events WHERE user_id=? AND id>=?
            AND COALESCE(NULLIF(name,''),event,'') IN ({placeholders})
            AND (id=? OR id<COALESCE((SELECT MIN(n.id) FROM events n
              WHERE n.user_id=? AND n.id>? AND COALESCE(NULLIF(n.name,''),n.event,'')
              IN ('funnel_start_command','growth_measurement_withdrawn')),9223372036854775807))
            ORDER BY id LIMIT 2001""",  # nosec B608 - fixed supported names via placeholders
        (user_id, entry["id"], *names, entry["id"], user_id, entry["id"]),
    ).fetchall()
    projections = conn.execute(
        "SELECT * FROM growth_conversion_outbox WHERE measurement_receipt=? AND user_id=? "
        "ORDER BY id LIMIT 2001", (receipt, user_id),
    ).fetchall()
    if len(event_rows) > 2000 or len(projections) > 2000:
        return {}, False, False
    expected = {}
    pending = False
    valid_evidence = True
    for raw in event_rows:
        row = dict(raw)
        mapped = map_event_to_conversion(row)
        if mapped is None:
            continue
        attribution = bounded_start_attribution(
            entry["meta"], source=entry["source"], correlation_id=receipt,
            created_at=entry["created_at"], platform=mapped["source_platform"],
            observed_at=row["created_at"] or row["ts"], require_consent=True,
        )
        if attribution.get("measurement_receipt") != receipt:
            continue
        processed = bool(row["growth_conversion_processed"])
        if mapped["conversion_type"] == "bot_start" and not require_start_projection and not processed:
            # Chooser's exact canonical start receipt already proves arrival;
            # only later outcomes await the bridge for its historical report.
            continue
        expected[mapped["external_event_id"]] = (mapped, normalize_attribution(attribution), processed,
                                                 canonical_evidence_time(row["created_at"] or row["ts"]))
        pending |= not processed
    outcomes: dict[str, datetime | None] = {}
    created = canonical_evidence_time(entry["created_at"])
    seen = set()
    money_seen = set()
    verified_money: list[VerifiedReceiptMoney] = []
    for raw in projections:
        projection = dict(raw)
        external_id = projection["external_event_id"]
        valid = (
            projection["mode"] == "dry_run" and projection["status"] == "planned"
            and not projection["dispatch_allowed"] and projection["target_provider"] == "none"
            and projection["measurement_scope"] == "first_party_link_v2"
        )
        when = None
        if projection["conversion_type"] in {"payment_success", "gift_paid"}:
            identity = (projection["source_platform"], external_id)
            if identity in money_seen:
                valid = False
            if valid:
                money_seen.add(identity)
                if money is None:
                    valid, when = verified_payment_projection(conn, projection, as_of=as_of)
                else:
                    valid, when = verified_payment_projection(conn, projection, as_of=as_of, money=verified_money)
        elif external_id in expected:
            mapped, attribution, processed, when = expected[external_id]
            valid = valid and processed and all(projection[key] == mapped[key] for key in (
                "conversion_type", "source_platform", "source_event", "user_id", "amount_minor", "currency",
            )) and parse_event_meta(projection["attribution_json"]) == attribution
            if valid:
                seen.add(external_id)
        else:
            valid = False
        if valid:
            kind = projection["conversion_type"]
            if created is None or when is None or not created <= when <= as_of:
                when = None
            outcome_names = [kind]
            if kind in {"payment_success", "gift_paid"}:
                outcome_names.append("paid_yookassa" if projection["source_platform"] == "yookassa" else "paid_stars")
            for name in outcome_names:
                if name not in outcomes:
                    outcomes[name] = when
                else:
                    prior = outcomes[name]
                    # Do not mask a conflicting timestamp with another event.
                    outcomes[name] = min(prior, when) if prior is not None and when is not None else None
        else:
            valid_evidence = False
    complete = (valid_evidence and (not require_start_projection or f"events:{entry['id']}" in expected)
                and seen == {key for key, value in expected.items() if value[2]})
    if money is not None and complete and not pending and created is not None:
        money.extend(fact for fact in verified_money if created <= fact.completed_at <= as_of)
    return outcomes, pending, complete


def _save_state(
    conn: Any,
    *,
    last_event_id: int,
    batch_size: int,
    inserted: int,
    duplicates: int,
    last_error: str = "",
) -> None:
    conn.execute(
        """
        INSERT INTO growth_conversion_bridge_state(
            bridge_name, last_event_id, last_batch_size, last_inserted,
            last_duplicates, last_error, updated_at
        ) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(bridge_name) DO UPDATE SET
            last_event_id=CASE WHEN excluded.last_event_id>growth_conversion_bridge_state.last_event_id
                               THEN excluded.last_event_id ELSE growth_conversion_bridge_state.last_event_id END,
            last_batch_size=excluded.last_batch_size,
            last_inserted=excluded.last_inserted,
            last_duplicates=excluded.last_duplicates,
            last_error=excluded.last_error,
            updated_at=excluded.updated_at
        """.strip(),
        (
            BRIDGE_NAME,
            int(last_event_id),
            int(batch_size),
            int(inserted),
            int(duplicates),
            str(last_error or "")[:500],
            _utc_now_iso(),
        ),
    )


def run_event_conversion_bridge_once(*, batch_size: int = 100) -> EventBridgeResult:
    size = max(1, min(int(batch_size), 500))
    with db() as conn:
        ensure_bridge_schema(conn)
        with tx(conn):
            cursor = _last_event_id(conn)
            rows = _event_rows(conn, batch_size=size)
            if not rows:
                return EventBridgeResult(last_event_id=cursor)

            inserted = 0
            duplicates = 0
            processed = 0
            last_event_id = cursor
            for row in rows:
                event_id = int(row.get("id") or 0)
                # CAS locks the same event for overlapping workers. The marker,
                # mapped conversion (or intentional ignore), and state commit
                # together; exception/rollback leaves the event pending.
                claimed = conn.execute("UPDATE events SET growth_conversion_processed=1 "
                                       "WHERE id=? AND growth_conversion_processed=0", (event_id,))
                if int(claimed.rowcount or 0) != 1:
                    continue
                processed += 1
                mapped = map_event_to_conversion(row)
                last_event_id = max(last_event_id, event_id)
                if mapped is None:
                    continue
                mapped["attribution"] = _latest_start_attribution(
                    conn,
                    user_id=int(row.get("user_id") or 0),
                    event_id=event_id,
                    platform=mapped["source_platform"],
                    occurred_at=row.get("created_at") or row.get("ts"),
                )
                if mapped["conversion_type"] == "bot_start" and (
                    not mapped["attribution"].get("measurement_receipt") or not _unique_entry_choice(conn, row)
                ):
                    # Malformed or ambiguous historical evidence cannot be
                    # confirmed, and must not permanently poison later events.
                    continue
                result = enqueue_conversion_dry_run_tx(conn, **mapped, event_bridge_owner=True)
                if result.error or not result.row_id:
                    raise GrowthBridgeUnavailable("conversion_projection_not_confirmed")
                if result.inserted:
                    inserted += 1
                else:
                    # Idempotency alone is not evidence that an existing row
                    # belongs to this event/account. Legacy valid unscoped rows
                    # remain historical; never rewrite their attribution.
                    existing = conn.execute(
                        "SELECT conversion_type,source_platform,source_event,external_event_id,user_id,mode,status,dispatch_allowed "
                        "FROM growth_conversion_outbox WHERE id=?", (result.row_id,),
                    ).fetchone()
                    expected = (mapped["conversion_type"], mapped["source_platform"], mapped["source_event"],
                                mapped["external_event_id"], mapped["user_id"], "dry_run", "planned", 0)
                    if existing is None or tuple(existing[i] for i in range(len(expected))) != expected:
                        raise GrowthBridgeUnavailable("conversion_projection_identity_conflict")
                    duplicates += 1

            if not processed:
                return EventBridgeResult(last_event_id=_last_event_id(conn))
            _save_state(
                conn,
                last_event_id=last_event_id,
                batch_size=processed,
                inserted=inserted,
                duplicates=duplicates,
            )
            return EventBridgeResult(
                processed=processed,
                inserted=inserted,
                duplicates=duplicates,
                last_event_id=_last_event_id(conn),
            )


def run_event_conversion_bridge_safe(*, batch_size: int = 100) -> EventBridgeResult:
    try:
        return run_event_conversion_bridge_once(batch_size=batch_size)
    except sqlite3.Error as exc:
        log.warning("Growth event conversion bridge skipped: %s", type(exc).__name__)
        return EventBridgeResult(error=f"{type(exc).__name__}:{exc}")
    except OSError as exc:
        log.warning("Growth event conversion bridge skipped: %s", type(exc).__name__)
        return EventBridgeResult(error=f"{type(exc).__name__}:{exc}")
    except GrowthBridgeUnavailable as exc:
        log.warning("Growth event conversion bridge unavailable: %s", exc)
        return EventBridgeResult(error=f"{type(exc).__name__}:{exc}")


def event_conversion_bridge_snapshot() -> dict[str, Any]:
    try:
        with db() as conn:
            ensure_bridge_schema(conn)
            # Worker and reports use the same event markers. The largest ID
            # is diagnostic only; a lower ID can commit while this job runs.
            selection, names, _, _ = _event_selection(conn)
            row = conn.execute(
                """
                SELECT st.bridge_name, st.last_event_id, st.last_batch_size, st.last_inserted,
                       st.last_duplicates, st.last_error, st.updated_at,
                       EXISTS(SELECT 1 FROM events WHERE """ + selection + """) AS pending_events
                FROM (SELECT 1 AS anchor) anchor
                LEFT JOIN growth_conversion_bridge_state st ON st.bridge_name=?
                """.strip(),
                (*names, BRIDGE_NAME),
            ).fetchone()
            data = _rowdict(row)
        return {
            "ok": True,
            "bridge_name": BRIDGE_NAME,
            "pending_events": bool(data.get("pending_events")),
            "last_event_id": int(data.get("last_event_id") or 0),
            "last_batch_size": int(data.get("last_batch_size") or 0),
            "last_inserted": int(data.get("last_inserted") or 0),
            "last_duplicates": int(data.get("last_duplicates") or 0),
            "last_error": str(data.get("last_error") or ""),
            "updated_at": str(data.get("updated_at") or ""),
        }
    except sqlite3.Error as exc:
        return {"ok": False, "bridge_name": BRIDGE_NAME, "error": f"{type(exc).__name__}:{exc}"}
    except OSError as exc:
        return {"ok": False, "bridge_name": BRIDGE_NAME, "error": f"{type(exc).__name__}:{exc}"}
    except GrowthBridgeUnavailable as exc:
        return {"ok": False, "bridge_name": BRIDGE_NAME, "error": f"{type(exc).__name__}:{exc}"}
    except (TypeError, ValueError) as exc:
        return {"ok": False, "bridge_name": BRIDGE_NAME, "error": f"{type(exc).__name__}:{exc}"}
