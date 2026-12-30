from __future__ import annotations
import logging


import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

from services.db import db
from services.probe_ledger import SYNTHETIC_USER_ID_RANGE


def _now_utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def log_event(user_id: int, name: str, meta: Any | None = None, *, conn=None):
    """
    Логирование событий.
    ВАЖНО: если вызывается внутри транзакции, передаём conn=conn, чтобы не ловить 'database is locked'.
    """
    payload = json.dumps(meta or {}, ensure_ascii=False)

    if conn is not None:
        conn.execute(
            "INSERT INTO events(user_id, name, meta, created_at) VALUES(?,?,?,?)",
            (user_id, name, payload, _now_utc_iso()),
        )
        return

    with db() as c:
        c.execute(
            "INSERT INTO events(user_id, name, meta, created_at) VALUES(?,?,?,?)",
            (user_id, name, payload, _now_utc_iso()),
        )


def funnel_counts(names: list[str]) -> dict[str, int]:
    """Возвращает количество уникальных пользователей по каждому событию.

    Используется в админ-панели для быстрой воронки.
    """
    if not names:
        return {}

    res: dict[str, int] = {n: 0 for n in names}
    sql = "SELECT COUNT(DISTINCT user_id) AS cnt FROM events WHERE name=? AND user_id<>0 AND user_id NOT BETWEEN ? AND ?"
    with db() as c:
        for name in names:
            row = c.execute(sql, (name, *SYNTHETIC_USER_ID_RANGE)).fetchone()
            try:
                res[name] = int((row[0] if row else 0) or 0)
            except (IndexError, TypeError, ValueError):
                logging.getLogger(__name__).exception("Bad row in events counts")
                res[name] = 0
    return res


def has_event_since(user_id: int, name: str, since_utc_iso: str) -> bool:
    """Есть ли у пользователя событие name, созданное не раньше since_utc_iso.

    since_utc_iso должен быть в формате ISO (как мы пишем в events.created_at).
    Функция нужна для идемпотентных проверок в автоворонке.
    """
    with db() as c:
        row = c.execute(
            "SELECT 1 FROM events WHERE user_id=? AND name=? AND created_at >= ? LIMIT 1",
            (int(user_id), str(name), str(since_utc_iso)),
        ).fetchone()
    return row is not None

from core.runtime.sovereignty.enforcement import get_current_token

# Cache PRAGMA table_info results per-process to avoid slow PRAGMA on every event write.
_EVENTS_COLS_CACHE: set[str] | None = None

def _events_cols(conn) -> set[str]:
    global _EVENTS_COLS_CACHE
    if _EVENTS_COLS_CACHE is None:
        try:
            _EVENTS_COLS_CACHE = {str(r[1]) for r in conn.execute("PRAGMA table_info(events)").fetchall()}
        except sqlite3.Error:
            _EVENTS_COLS_CACHE = {"user_id","name","meta","created_at"}
        except (IndexError, TypeError, ValueError):
            _EVENTS_COLS_CACHE = {"user_id","name","meta","created_at"}
    return _EVENTS_COLS_CACHE


def log_runtime_event(
    user_id: int,
    *,
    event_type: str,
    payload: Any | None = None,
    source: str = "telegram",
    correlation_id: str | None = None,
    decision_id: str | None = None,
    conn=None,
    strict: bool = False,
) -> None:
    """Event v2 per Constitution, but backward-compatible with legacy `events` table.

    Writes into `events` using only columns that actually exist in the DB schema.
    Best-effort by default; strict transaction owners can require an atomic receipt.
    """
    tok = get_current_token()

    did = decision_id or (getattr(tok, "decision_id", None) if tok else None)
    corr = correlation_id or (getattr(tok, "nonce", None) if tok else None)

    meta_obj = payload or {}
    payload_json = json.dumps(meta_obj, ensure_ascii=False)
    ts = _now_utc_iso()

    # Legacy columns (always present in our project DBs)
    name = str(event_type)

    def _write(c):
        cols = _events_cols(c)
        base_values = (int(user_id), name, payload_json, ts)

        # Full v2 schema.
        if {
            "event_type",
            "source",
            "payload",
            "timestamp_utc",
            "decision_id",
            "correlation_id",
        }.issubset(cols):
            c.execute(
                """
                INSERT INTO events(
                    user_id, name, meta, created_at,
                    event_type, source, payload, timestamp_utc, decision_id, correlation_id
                )
                VALUES(?,?,?,?,?,?,?,?,?,?)
                """,
                (*base_values, name, str(source), payload_json, ts, did, corr),
            )
            return

        if strict:
            raise RuntimeError("event_receipt_schema_unavailable")

        # Common v2-lite schema without decision/correlation columns.
        if {"event_type", "source", "payload", "timestamp_utc"}.issubset(cols):
            c.execute(
                """
                INSERT INTO events(
                    user_id, name, meta, created_at,
                    event_type, source, payload, timestamp_utc
                )
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (*base_values, name, str(source), payload_json, ts),
            )
            return

        # Legacy schema.
        c.execute(
            "INSERT INTO events(user_id, name, meta, created_at) VALUES(?,?,?,?)",
            base_values,
        )

    try:
        if conn is not None:
            _write(conn)
            return
        with db() as c:
            _write(c)
    except sqlite3.Error:
        if strict:
            raise
        logging.getLogger(__name__).exception("event storage failed (best-effort)")
    except (TypeError, ValueError, KeyError):
        if strict:
            raise
        logging.getLogger(__name__).exception("invalid runtime event (best-effort)")


def record_confirmed_tariff_surface(user_id: int, *, platform: str, external_user_id: str) -> bool:
    """Record one accepted package surface (not payment) at its canonical owner.

    Call only after a concrete provider delivery receipt. Both existing funnel
    markers commit together under the same current account binding. A storage
    failure after external delivery is optional telemetry, never a send retry.
    """
    from services.accounts.identity import lock_verified_account_identity

    try:
        with db() as conn:
            if not lock_verified_account_identity(
                conn, account_id=user_id, platform=platform,
                external_user_id=external_user_id, allow_ordinary=True,
            ):
                return False
            for event_name in ("view_tariffs", "sub_menu_open"):
                log_runtime_event(user_id, event_type=event_name, source=platform,
                                  payload={"surface": "package_checkout"}, conn=conn, strict=True)
        return True
    except Exception as exc:  # validator: allow-wide-except
        # Already-delivered UI must not be sent again because optional telemetry
        # failed. Never log the user, provider response or advertising payload.
        logging.getLogger(__name__).warning("Tariff telemetry unavailable: %s", type(exc).__name__)
        return False
