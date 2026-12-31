from __future__ import annotations

import json
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from core.time_utils import normalize_utc_iso, utc_now_iso
from services.db import db, tx
from services.db.runtime import CONFIG
from services.job_keys import default_job_key

log = logging.getLogger(__name__)


def _sql_placeholders(count: int) -> str:
    """Return a validated SQL placeholder list for parameterized IN clauses.

    Only the placeholder fragment is generated dynamically; all values remain
    bound parameters passed separately to conn.execute().
    """
    count = int(count)
    if count <= 0:
        raise ValueError("placeholder count must be positive")
    return ",".join("?" for _ in range(count))


@dataclass
class ClaimedJob:
    id: int
    user_id: int
    job_type: str
    run_at_utc: str
    payload: str
    job_key: str
    retries: int
    lock_token: str


def _row_get(row: Any, key: str, index: int) -> Any:
    if hasattr(row, "keys"):
        try:
            return row[key]
        except KeyError:
            pass
        except TypeError:
            pass
        except IndexError:
            pass
    return row[index]


def _row_get_optional(row: Any, key: str, index: int) -> Any:
    try:
        return _row_get(row, key, index)
    except KeyError:
        return None
    except TypeError:
        return None
    except IndexError:
        return None


def _claimed_jobs_from_rows(rows: list[Any], *, fallback_token: str) -> list[ClaimedJob]:
    out: list[ClaimedJob] = []
    for row in rows:
        out.append(
            ClaimedJob(
                id=int(_row_get(row, "id", 0)),
                user_id=int(_row_get(row, "user_id", 1)),
                job_type=str(_row_get(row, "job_type", 2)),
                run_at_utc=str(_row_get(row, "run_at_utc", 3)),
                payload=str(_row_get(row, "payload", 4) or "{}"),
                job_key=str(_row_get(row, "job_key", 5) or ""),
                retries=int(_row_get(row, "retries", 6) or 0),
                lock_token=str(_row_get(row, "lock_token", 7) or fallback_token),
            )
        )
    return out


def _idempotency_created_at_epoch() -> int:
    return int(datetime.fromisoformat(utc_now_iso()).timestamp())


def _job_delivery_key_from_row(row: Any) -> tuple[int, str] | None:
    raw_user_id = _row_get_optional(row, "user_id", 0)
    raw_job_type = _row_get_optional(row, "job_type", 1)
    raw_job_key = _row_get_optional(row, "job_key", 2)

    try:
        user_id = int(raw_user_id)
    except TypeError:
        return None
    except ValueError:
        return None

    job_type = str(raw_job_type or "").strip()
    job_key = str(raw_job_key or "").strip()
    if not job_type or not job_key:
        return None
    return user_id, f"job:{job_type}:{job_key}"


def _mark_job_delivery_done(conn: Any, row: Any) -> None:
    marker = _job_delivery_key_from_row(row)
    if marker is None:
        return
    user_id, delivery_key = marker
    conn.execute(
        "INSERT OR IGNORE INTO idempotency(user_id, key, created_at) VALUES(?,?,?)",
        (user_id, delivery_key, _idempotency_created_at_epoch()),
    )


def _release_job_delivery_marker(conn: Any, job_id: int) -> None:
    """Clean up legacy pre-effect delivery markers after a lost lock.

    Older Engine.tick versions wrote the job idempotency marker before executing
    the effect. The current contract writes the marker from mark_done() only
    after successful completion, but this cleanup remains for existing rows and
    safe recovery from deployments that still have a stale pre-effect marker.
    """
    try:
        row = conn.execute(
            "SELECT user_id, job_type, job_key FROM jobs WHERE id=? LIMIT 1",
            (int(job_id),),
        ).fetchone()
    except sqlite3.Error:
        log.exception("SQLite failure while releasing idempotency marker job_id=%s", job_id)
        return
    except RuntimeError:
        log.exception("DB runtime failure while releasing idempotency marker job_id=%s", job_id)
        return
    if not row:
        return
    marker = _job_delivery_key_from_row(row)
    if marker is None:
        return
    user_id, delivery_key = marker
    try:
        conn.execute(
            "DELETE FROM idempotency WHERE user_id=? AND key=?",
            (user_id, delivery_key),
        )
    except sqlite3.Error:
        log.exception(
            "SQLite failure while deleting lost-lock marker job_id=%s delivery_key=%s",
            job_id,
            delivery_key,
        )
    except RuntimeError:
        log.exception(
            "DB runtime failure while deleting lost-lock marker job_id=%s delivery_key=%s",
            job_id,
            delivery_key,
        )


def _insert_job_row(conn: Any, *, user_id: int, job_type: str, run_at_utc: str, encoded_payload: str, job_key: str, postgres: bool) -> bool:
    # One insertion owner for ordinary enqueue and atomic schedule replacement.
    params = (int(user_id), str(job_type), run_at_utc, encoded_payload, str(job_key))
    if postgres:
        cur = conn.execute(
            """INSERT INTO jobs(user_id, job_type, run_at_utc, payload, job_key,
                   retries, locked_at, lock_token, done_at, last_error)
               VALUES(?,?,?,?,?, 0, NULL, NULL, NULL, NULL)
               ON CONFLICT (job_key) WHERE job_key IS NOT NULL DO NOTHING""", params)
    else:
        cur = conn.execute(
            """INSERT OR IGNORE INTO jobs(user_id, job_type, run_at_utc, payload, job_key,
                   retries, locked_at, lock_token, done_at, last_error)
               VALUES(?,?,?,?,?, 0, NULL, NULL, NULL, NULL)""", params)
    return int(getattr(cur, "rowcount", 0) or 0) == 1


def _add_job_postgres(
    *,
    user_id: int,
    job_type: str,
    run_at_utc: str,
    encoded_payload: str,
    job_key: str,
) -> bool:
    """Idempotently enqueue a Postgres job with DB-enforced job_key uniqueness.

    The schema owns the invariant through the partial unique index
    idx_jobs_job_key on jobs(job_key) where job_key is not null. The advisory
    lock is retained only as a low-cost contention guard for concurrent workers;
    correctness no longer depends on a pre-insert existence check.
    """
    with db() as conn:
        with tx(conn):
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(?)::bigint)", (str(job_key),))
            return _insert_job_row(conn, user_id=user_id, job_type=job_type,
                                   run_at_utc=run_at_utc, encoded_payload=encoded_payload, job_key=job_key, postgres=True)


def add_job(
    user_id: int,
    job_type: str,
    run_at_utc: str,
    payload: dict | None = None,
    *,
    job_key: str | None = None,
) -> bool:
    """Enqueue a job (UTC ISO timebase).

    - run_at_utc is always normalized to tz-aware UTC ISO.
    - job_key is used for idempotent enqueue; duplicates become no-op.
    """
    run_at_utc = normalize_utc_iso(run_at_utc)
    payload_obj = payload or {}
    if job_key is None:
        job_key = default_job_key(int(user_id), str(job_type), run_at_utc, payload_obj)
    encoded_payload = json.dumps(payload_obj, ensure_ascii=False)

    if CONFIG.uses_postgres:
        return _add_job_postgres(
            user_id=int(user_id),
            job_type=str(job_type),
            run_at_utc=run_at_utc,
            encoded_payload=encoded_payload,
            job_key=str(job_key),
        )

    with db() as conn:
        with tx(conn):
            return _insert_job_row(conn, user_id=user_id, job_type=job_type,
                                   run_at_utc=run_at_utc, encoded_payload=encoded_payload, job_key=str(job_key), postgres=False)


def enqueue_post_prompt(user_id: int, session_id: int, run_at_utc: str) -> bool:
    """Keep one durable POST prompt per session; a repeat never deletes it.

    Reuse a queued or claimed legacy job. If it is not claimed, a listening
    confirmation can accelerate a prior scheduled reminder. The final send
    marker is owned by Engine._post_prompt, not an optimistic enqueue marker.
    """
    uid, sid = int(user_id), int(session_id)
    if sid <= 0:
        raise ValueError("invalid mood session")
    when = normalize_utc_iso(run_at_utc)
    payload = {"session_id": str(sid), "run_at": int(datetime.fromisoformat(when).timestamp())}
    encoded = json.dumps(payload, ensure_ascii=False)
    with db() as conn:
        with tx(conn):
            if CONFIG.uses_postgres:
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(?)::bigint)", (f"post_prompt:{uid}:{sid}",))
            else:
                conn.execute("BEGIN IMMEDIATE")
            session = conn.execute(
                "SELECT kind, audio_sent, pre_score, post_score FROM mood_sessions WHERE id=? AND user_id=?",
                (sid, uid),
            ).fetchone()
            if (session is None or int(session["audio_sent"] or 0) != 1 or
                    session["pre_score"] is None or session["post_score"] is not None):
                return False
            final_key = f"{session['kind']}:post_prompt_sent:{sid}"
            if conn.execute("SELECT 1 FROM idempotency WHERE user_id=? AND key=?", (uid, final_key)).fetchone():
                return False
            select = ("SELECT id,run_at_utc,locked_at,payload FROM jobs WHERE user_id=? AND job_type='post_prompt' "
                      "AND done_at IS NULL ORDER BY id")
            if CONFIG.uses_postgres:
                select += " FOR UPDATE"
            for row in conn.execute(select, (uid,)).fetchall():
                try:
                    stored = json.loads(row["payload"] or "{}")
                except (TypeError, ValueError):
                    continue
                if not isinstance(stored, dict) or str(stored.get("session_id", "")) != str(sid):
                    continue
                if row["locked_at"] is None and when < row["run_at_utc"]:
                    conn.execute("UPDATE jobs SET run_at_utc=?,payload=? WHERE id=? AND locked_at IS NULL AND done_at IS NULL",
                                 (when, encoded, row["id"]))
                return False
            # A previous terminal job may have failed before delivering its prompt.
            # A new explicit action can retry without reusing a completed job key.
            key = default_job_key(uid, "post_prompt", when, payload)
            if _insert_job_row(conn, user_id=uid, job_type="post_prompt", run_at_utc=when,
                               encoded_payload=encoded, job_key=key, postgres=CONFIG.uses_postgres):
                return True
            return _insert_job_row(conn, user_id=uid, job_type="post_prompt", run_at_utc=when,
                                   encoded_payload=encoded, job_key=f"{key}:{uuid.uuid4().hex}", postgres=CONFIG.uses_postgres)


class _DemoScheduleConflict(Exception):
    """An existing delivery is active or the requested replacement cannot be committed."""


def replace_demo_schedule(user_id: int, run_at_utc: str, payload: dict, *, reminder_at_utc: str | None = None) -> bool:
    """Atomically replace the user's pending demo and optional reminder.

    Never remove an already-claimed delivery; the engine may be transmitting it.
    A conflicting insertion rolls back the cancellation, including the old reminder.
    Concurrent rescheduling shares one per-user transaction fence on both engines.
    """
    uid = int(user_id)
    if payload.get("kind") not in {"work", "home"}:
        raise ValueError("unsupported demo kind")
    if payload.get("platform", "telegram") not in {"telegram", "vk", "max"}:
        raise ValueError("unsupported demo platform")
    delivery = normalize_utc_iso(run_at_utc)
    planned = [("demo_send", delivery)]
    if reminder_at_utc is not None:
        reminder = normalize_utc_iso(reminder_at_utc)
        if reminder >= delivery:
            raise ValueError("demo reminder must precede delivery")
        planned.append(("demo_reminder", reminder))
    try:
        with db() as conn:
            with tx(conn):
                select = "SELECT id, locked_at FROM jobs WHERE user_id=? AND done_at IS NULL AND job_type IN ('demo_send','demo_reminder')"
                if CONFIG.uses_postgres:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtext(?)::bigint)", (f"demo_schedule:{uid}",))
                    # Wait for an in-progress claim transaction before inspecting its lease.
                    pending = conn.execute(select + " FOR UPDATE", (uid,)).fetchall()
                else:
                    conn.execute("BEGIN IMMEDIATE")
                    pending = conn.execute(select, (uid,)).fetchall()
                if any(_row_get(row, "locked_at", 1) is not None for row in pending):
                    raise _DemoScheduleConflict
                conn.execute("DELETE FROM jobs WHERE user_id=? AND done_at IS NULL AND job_type IN ('demo_send','demo_reminder')", (uid,))
                for job_type, when in planned:
                    job_payload = dict(payload) if job_type == "demo_send" else {
                        key: payload[key] for key in ("kind", "platform") if key in payload
                    }
                    if not _insert_job_row(conn, user_id=uid, job_type=job_type, run_at_utc=when,
                                           encoded_payload=json.dumps(job_payload, ensure_ascii=False),
                                           job_key=default_job_key(uid, job_type, when, job_payload), postgres=CONFIG.uses_postgres):
                        raise _DemoScheduleConflict
    except _DemoScheduleConflict:
        return False
    return True


class _ContinueReminderConflict(Exception):
    """The previous reminder is active or the replacement could not be committed."""


def replace_continue_reminder(user_id: int, run_at_utc: str, payload: dict) -> bool:
    """Replace only the continuation reminder, atomically and without deleting a claimed job."""
    uid = int(user_id)
    when = normalize_utc_iso(run_at_utc)
    job_type = "remind_continue"
    encoded = json.dumps(payload, ensure_ascii=False)
    try:
        with db() as conn:
            with tx(conn):
                select = "SELECT id,locked_at FROM jobs WHERE user_id=? AND job_type=? AND done_at IS NULL"
                if CONFIG.uses_postgres:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtext(?)::bigint)", (f"continue_reminder:{uid}",))
                    pending = conn.execute(select + " FOR UPDATE", (uid, job_type)).fetchall()
                else:
                    conn.execute("BEGIN IMMEDIATE")
                    pending = conn.execute(select, (uid, job_type)).fetchall()
                if any(_row_get(row, "locked_at", 1) is not None for row in pending):
                    raise _ContinueReminderConflict
                conn.execute("DELETE FROM jobs WHERE user_id=? AND job_type=? AND done_at IS NULL", (uid, job_type))
                if not _insert_job_row(
                    conn, user_id=uid, job_type=job_type, run_at_utc=when, encoded_payload=encoded,
                    job_key=default_job_key(uid, job_type, when, payload), postgres=CONFIG.uses_postgres,
                ):
                    raise _ContinueReminderConflict
    except _ContinueReminderConflict:
        return False
    return True


@dataclass(frozen=True)
class DemoJobStatus:
    kind: str
    platform: str
    scheduled_at_utc: str | None
    next_attempt_at_utc: str
    state: str


def latest_demo_job_status(user_id: int, *, now_utc: str) -> DemoJobStatus | None:
    """Read the actual queue, not the optimistic schedule event.

    Retry timestamps change; the original instant remains in the canonical
    job key. A completed retry from an older runtime may retain last_error,
    so prefer the existing exact completion marker when classifying it.
    """
    now_utc = normalize_utc_iso(now_utc)
    uid = int(user_id)
    with db() as conn:
        row = conn.execute(
            """SELECT j.payload,j.run_at_utc,j.job_key,j.done_at,j.locked_at,j.retries,j.last_error,
                      i.key AS completed_key
               FROM jobs j LEFT JOIN idempotency i
                 ON i.user_id=j.user_id AND i.key=('job:demo_send:' || j.job_key)
               WHERE j.user_id=? AND j.job_type='demo_send'
               ORDER BY CASE WHEN j.done_at IS NULL THEN 0 ELSE 1 END,j.id DESC LIMIT 1""",
            (uid,),
        ).fetchone()
    if row is None:
        return None
    # Validate persisted data at each boundary; do not suppress unrelated
    # programming errors or allow unhashable JSON fields to escape the menu.
    try:
        payload = json.loads(row["payload"] or "{}")
    except (TypeError, ValueError):
        log.warning("Invalid demo schedule payload for account %s", uid)
        return None
    if not isinstance(payload, dict):
        return None
    kind, platform = payload.get("kind"), payload.get("platform", "telegram")
    if kind not in ("work", "home") or platform not in ("telegram", "vk", "max"):
        return None
    try:
        next_attempt = normalize_utc_iso(row["run_at_utc"])
        retries = int(row["retries"] or 0)
    except (TypeError, ValueError, OverflowError):
        log.warning("Invalid demo schedule time or retry count for account %s", uid)
        return None
    key_parts = str(row["job_key"] or "").split(":")
    # No fabricated original time for legacy keys with no encoded instant.
    scheduled = next_attempt if retries == 0 else None
    if key_parts[:3] == ["j", "demo_send", str(uid)] and len(key_parts) == 5:
        try:
            scheduled = datetime.fromtimestamp(int(key_parts[3]), tz=datetime.fromisoformat(next_attempt).tzinfo).isoformat()
        except (ValueError, OverflowError, OSError):
            log.warning("Invalid original demo schedule timestamp for account %s", uid)
            return None
    if row["done_at"] is not None:
        state = "processed" if row["completed_key"] or not row["last_error"] else "failed"
    elif row["locked_at"] is not None:
        state = "processing"
    elif retries > 0:
        state = "retry"
    else:
        state = "planned" if next_attempt > now_utc else "due"
    return DemoJobStatus(kind, platform, scheduled, next_attempt, state)


def demo_queue_counts(*, now_utc: str, since_utc: str) -> dict[str, int]:
    """Admin counters sourced from the same durable scheduler, without PII."""
    now_utc, since_utc = normalize_utc_iso(now_utc), normalize_utc_iso(since_utc)
    with db() as conn:
        row = conn.execute(
            """SELECT
              SUM(CASE WHEN j.done_at IS NULL AND j.run_at_utc>? AND COALESCE(j.retries,0)=0 THEN 1 ELSE 0 END) AS planned,
              SUM(CASE WHEN j.done_at IS NULL AND j.run_at_utc<=? THEN 1 ELSE 0 END) AS due,
              SUM(CASE WHEN j.done_at IS NULL AND COALESCE(j.retries,0)>0 THEN 1 ELSE 0 END) AS retrying,
              SUM(CASE WHEN j.done_at>=? AND j.last_error IS NOT NULL AND i.key IS NULL THEN 1 ELSE 0 END) AS failed,
              SUM(CASE WHEN j.done_at>=? AND (j.last_error IS NULL OR i.key IS NOT NULL) THEN 1 ELSE 0 END) AS processed
               FROM jobs j LEFT JOIN idempotency i
                 ON i.user_id=j.user_id AND i.key=('job:demo_send:' || j.job_key)
               WHERE j.job_type='demo_send' AND (j.done_at IS NULL OR j.done_at>=?)""",
            (now_utc, now_utc, since_utc, since_utc, since_utc),
        ).fetchone()
    return {key: int(row[key] or 0) for key in ("planned", "due", "retrying", "failed", "processed")}


def cancel_jobs(user_id: int, job_types: list[str] | None = None, prefix: str | None = None) -> None:
    user_id = int(user_id)
    if not job_types and not prefix:
        return
    with db() as conn:
        with tx(conn):
            if job_types:
                placeholders = _sql_placeholders(len(job_types))
                conn.execute(
                    # placeholders are generated from a validated count;
                    # values are still passed as bound parameters.
                    f"DELETE FROM jobs WHERE user_id=? AND done_at IS NULL AND job_type IN ({placeholders})",  # nosec B608
                    [user_id, *job_types],
                )
            if prefix:
                conn.execute(
                    "DELETE FROM jobs WHERE user_id=? AND done_at IS NULL AND job_type LIKE ?",
                    (user_id, f"{prefix}%"),
                )


def cancel_funnel(user_id: int) -> None:
    cancel_jobs(int(user_id), prefix="funnel_")


def cancel_funnel2(user_id: int) -> None:
    cancel_jobs(int(user_id), prefix="funnel2_")


def cancel_post_prompt(user_id: int, session_id: int | str) -> None:
    user_id = int(user_id)
    sid = str(session_id).strip()
    if not sid:
        return
    pat1 = f'"session_id":"{sid}"'
    pat2 = f'"session_id": "{sid}"'
    with db() as conn:
        with tx(conn):
            conn.execute(
                "DELETE FROM jobs WHERE user_id=? AND done_at IS NULL AND job_type=? AND (payload LIKE ? OR payload LIKE ?)",
                (user_id, "post_prompt", f"%{pat1}%", f"%{pat2}%"),
            )


# The restricted proof may claim a POST prompt only when the persisted payload
# names an already delivered demo belonging to the designated actor. Engine
# independently parses the exact session ID and revalidates before any effect.
_CANDIDATE_DEMO_CLAIM_FILTER = """
    AND user_id=? AND run_at_utc>=? AND run_at_utc<?
    AND (job_type IN ('demo_send','demo_reminder') OR (
        job_type='post_prompt' AND EXISTS (
            SELECT 1 FROM mood_sessions m
            WHERE m.user_id=jobs.user_id AND m.source='demo' AND m.audio_sent=1
              AND m.pre_score IS NOT NULL AND m.post_score IS NULL
              AND (jobs.payload LIKE (? || CAST(m.id AS TEXT) || ?)
                   OR jobs.payload LIKE (? || CAST(m.id AS TEXT) || ?))
        )
    ))
"""


def _claim_due_jobs_postgres(*, now_utc_iso: str, stale_before: str, limit: int, token: str, demo_user_id: int | None = None, demo_window: tuple[str, str] | None = None) -> list[ClaimedJob]:
    """Atomically claim due jobs using native Postgres row locks."""
    scope = _CANDIDATE_DEMO_CLAIM_FILTER if demo_user_id is not None else ""
    scope_params = (demo_user_id, *(demo_window or ()), '%"session_id": "', '"%', '%"session_id":"', '"%') if demo_user_id is not None else ()
    with db() as conn:
        with tx(conn):
            rows = conn.execute(
                f"""
                WITH due AS (
                    SELECT id
                    FROM jobs
                    WHERE done_at IS NULL
                      AND run_at_utc <= ?
                      AND (locked_at IS NULL OR locked_at <= ?)
                      {scope}
                    ORDER BY id ASC
                    LIMIT ?
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE jobs
                SET locked_at=?, lock_token=?
                FROM due
                WHERE jobs.id = due.id
                  AND jobs.done_at IS NULL
                RETURNING jobs.id, jobs.user_id, jobs.job_type, jobs.run_at_utc,
                          jobs.payload, jobs.job_key, jobs.retries, jobs.lock_token
                """.strip(),  # nosec B608 - fixed optional scope and bound user id
                (now_utc_iso, stale_before, *scope_params, int(limit), now_utc_iso, token),
            ).fetchall()
    return _claimed_jobs_from_rows(list(rows), fallback_token=token)


def _claim_due_jobs_sqlite(*, now_utc_iso: str, stale_before: str, limit: int, token: str, demo_user_id: int | None = None, demo_window: tuple[str, str] | None = None) -> list[ClaimedJob]:
    scope = _CANDIDATE_DEMO_CLAIM_FILTER if demo_user_id is not None else ""
    scope_params = (demo_user_id, *(demo_window or ()), '%"session_id": "', '"%', '%"session_id":"', '"%') if demo_user_id is not None else ()
    with db() as conn:
        with tx(conn):
            rows = conn.execute(
                f"""
                SELECT id, user_id, job_type, run_at_utc, payload, job_key, retries
                FROM jobs
                WHERE done_at IS NULL
                  AND run_at_utc <= ?
                  AND (locked_at IS NULL OR locked_at <= ?)
                  {scope}
                ORDER BY id ASC
                LIMIT ?
                """.strip(),  # nosec B608 - fixed optional scope and bound user id
                (now_utc_iso, stale_before, *scope_params, int(limit)),
            ).fetchall()

            if not rows:
                return []

            ids = [int(_row_get(row, "id", 0)) for row in rows]
            placeholders = _sql_placeholders(len(ids))

            update_sql = (
                "UPDATE jobs "
                "SET locked_at=?, lock_token=? "
                f"WHERE id IN ({placeholders}) "  # nosec B608
                "AND done_at IS NULL "
                "AND (locked_at IS NULL OR locked_at <= ?)"
            )
            conn.execute(
                update_sql,
                [now_utc_iso, token, *ids, stale_before],
            )

            select_sql = (
                "SELECT id, user_id, job_type, run_at_utc, payload, job_key, retries, lock_token "
                "FROM jobs "
                "WHERE lock_token=? "
                f"AND id IN ({placeholders}) "  # nosec B608
                "ORDER BY id ASC"
            )
            claimed = conn.execute(
                select_sql,
                [token, *ids],
            ).fetchall()

    return _claimed_jobs_from_rows(list(claimed), fallback_token=token)


def claim_due_jobs(now_utc_iso: str, *, limit: int = 50, lock_ttl_sec: int = 120, demo_user_id: int | None = None, demo_window: tuple[str, str] | None = None) -> list[ClaimedJob]:
    """Claim due jobs with a DB lock.

    In production/Postgres this is a native atomic UPDATE ... RETURNING claim with
    FOR UPDATE SKIP LOCKED. SQLite keeps the previous local/dev implementation.
    """
    now_utc_iso = normalize_utc_iso(now_utc_iso)
    now_dt = datetime.fromisoformat(now_utc_iso)
    stale_before = (now_dt - timedelta(seconds=int(lock_ttl_sec))).replace(microsecond=0).isoformat()
    token = uuid.uuid4().hex
    if (demo_user_id is None) != (demo_window is None):
        raise ValueError("Candidate demo user and lease window must be supplied together")
    scope_kwargs: dict[str, Any] = {}
    if demo_user_id is not None and demo_window is not None:
        if type(demo_user_id) is not int or demo_user_id <= 0:
            raise ValueError("Invalid candidate demo user")
        begin, end = (normalize_utc_iso(value) for value in demo_window)
        if begin >= end:
            raise ValueError("Invalid candidate demo lease window")
        scope_kwargs = {"demo_user_id": demo_user_id, "demo_window": (begin, end)}
    if CONFIG.uses_postgres:
        return _claim_due_jobs_postgres(now_utc_iso=now_utc_iso, stale_before=stale_before, limit=int(limit), token=token, **scope_kwargs)
    return _claim_due_jobs_sqlite(now_utc_iso=now_utc_iso, stale_before=stale_before, limit=int(limit), token=token, **scope_kwargs)


def lock_job(job_id: int, lock_token: str) -> bool:
    with db() as conn:
        with tx(conn):
            row = conn.execute(
                "SELECT 1 FROM jobs WHERE id=? AND lock_token=? AND done_at IS NULL",
                (int(job_id), str(lock_token)),
            ).fetchone()
            if row:
                return True
            _release_job_delivery_marker(conn, int(job_id))
            return False


def mark_done(job_id: int, lock_token: str, *, last_error: str | None = None) -> bool:
    with db() as conn:
        with tx(conn):
            row = conn.execute(
                "SELECT user_id, job_type, job_key FROM jobs WHERE id=? AND lock_token=? AND done_at IS NULL LIMIT 1",
                (int(job_id), str(lock_token)),
            ).fetchone()
            if not row:
                return False
            cur = conn.execute(
                """
                UPDATE jobs
                SET done_at=?, locked_at=NULL, lock_token=NULL, last_error=?
                WHERE id=? AND lock_token=? AND done_at IS NULL
                """.strip(),
                (utc_now_iso(), last_error, int(job_id), str(lock_token)),
            )
            updated = int(getattr(cur, "rowcount", 0) or 0) == 1
            if updated and last_error is None:
                _mark_job_delivery_done(conn, row)
            return updated


def reschedule(job: ClaimedJob, retry_at_utc: str, *, last_error: str | None = None) -> bool:
    """Reschedule a claimed job.

    - increments retries
    - updates job_key to a new attempt suffix so retries are not blocked by idempotency
    """
    retry_at_utc = normalize_utc_iso(retry_at_utc)
    base = str(job.job_key or "").split(":a", 1)[0]
    new_retries = int(job.retries) + 1
    new_key = f"{base}:a{new_retries}" if base else f"retry:{job.id}:a{new_retries}"

    with db() as conn:
        with tx(conn):
            cur = conn.execute(
                """
                UPDATE jobs
                SET run_at_utc=?, retries=?, job_key=?, locked_at=NULL, lock_token=NULL, last_error=?
                WHERE id=? AND lock_token=? AND done_at IS NULL
                """.strip(),
                (retry_at_utc, int(new_retries), str(new_key), last_error, int(job.id), str(job.lock_token)),
            )
            return int(getattr(cur, "rowcount", 0) or 0) == 1
