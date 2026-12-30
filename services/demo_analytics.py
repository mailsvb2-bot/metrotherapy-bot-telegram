from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from services.db import db, tx
from services.events import log_event
from services.probe_ledger import SYNTHETIC_USER_ID_RANGE



def record_demo_sent(user_id: int, kind: str, message_id: int, sent_at_utc: str, voice_duration_sec: int | None):
    with db() as conn, tx(conn):
        result = conn.execute(
            """
            INSERT INTO demo_events(user_id, kind, message_id, sent_at_utc, voice_duration_sec)
            VALUES(?,?,?,?,?) ON CONFLICT(user_id, kind, message_id) DO NOTHING
            """,
            (int(user_id), kind, int(message_id), sent_at_utc, voice_duration_sec),
        )
        if result.rowcount == 1:
            log_event(user_id, "demo_sent", {"kind": kind, "message_id": message_id, "duration": voice_duration_sec}, conn=conn)


def record_demo_ack(user_id: int, kind: str, message_id: int, ack_at_utc: str) -> bool:
    with db() as conn, tx(conn):
        row = conn.execute(
            "SELECT id, sent_at_utc, ack_at_utc FROM demo_events WHERE user_id=? AND kind=? AND message_id=?",
            (int(user_id), kind, int(message_id)),
        ).fetchone()
        if not row:
            return False
        if row["ack_at_utc"]:
            return True

        sent = datetime.fromisoformat(row["sent_at_utc"])
        ack = datetime.fromisoformat(ack_at_utc)
        if ack < sent:
            return False
        delay = int((ack - sent).total_seconds())
        result = conn.execute(
            "UPDATE demo_events SET ack_at_utc=?, ack_delay_sec=? WHERE id=? AND ack_at_utc IS NULL",
            (ack_at_utc, delay, int(row["id"])),
        )
        if result.rowcount == 1:
            log_event(user_id, "demo_ack", {"kind": kind, "message_id": message_id, "delay_sec": delay}, conn=conn)
    return True


def ordered_demo_evidence(start_utc: str | None = None, end_utc: str | None = None) -> dict[str, int]:
    """Unique accounts by distinct delivered tracks, in actual delivery order.

    Delivery may include a native VK audio-access link; completion is a manual
    confirmation, not evidence that the audio played to its end. Rank tracks
    before applying the reporting window so a historical first demo cannot
    become a new first demo.
    """
    with db() as conn:
        rows = conn.execute(
            """
            WITH first_track AS (
                SELECT user_id, kind, sent_at_utc AS sent_at, id,
                    ROW_NUMBER() OVER (PARTITION BY user_id, kind ORDER BY sent_at_utc, id) AS duplicate_rank
                FROM demo_events WHERE kind IN ('work','home') AND user_id<>0 AND user_id NOT BETWEEN ? AND ?
            ), ordered AS (
                SELECT user_id, kind, sent_at,
                    ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY sent_at, id) AS position
                FROM first_track WHERE duplicate_rank=1
            ), evidence AS (
                SELECT o.*,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM demo_events d WHERE d.user_id=o.user_id AND d.kind=o.kind
                        AND d.ack_at_utc>=d.sent_at_utc
                        AND d.ack_at_utc>=? AND d.ack_at_utc<?
                    ) OR EXISTS (
                        SELECT 1 FROM user_audio_timeline t WHERE t.user_id=o.user_id
                        AND t.sequence_key='demo' AND t.event_type='manual_confirmed'
                        AND t.anchor=CASE o.kind WHEN 'work' THEN 1 ELSE 2 END
                        AND t.created_at>=o.sent_at
                        AND t.created_at>=? AND t.created_at<?
                    ) THEN 1 ELSE 0 END AS confirmed
                FROM ordered o
                WHERE o.sent_at<?
            )
            SELECT position,
                SUM(CASE WHEN sent_at>=? THEN 1 ELSE 0 END) AS delivered,
                SUM(confirmed) AS confirmed
            FROM evidence GROUP BY position
            """,
            (*SYNTHETIC_USER_ID_RANGE, start_utc or "", end_utc or "9999", start_utc or "", end_utc or "9999",
             end_utc or "9999", start_utc or ""),
        ).fetchall()
    counts = {
        "first_delivered": 0, "first_confirmed": 0,
        "second_delivered": 0, "second_confirmed": 0,
    }
    for row in rows:
        stage = {1: "first", 2: "second"}.get(int(row["position"]))
        if stage:
            counts[f"{stage}_delivered"] = int(row["delivered"] or 0)
            counts[f"{stage}_confirmed"] = int(row["confirmed"] or 0)
    return counts


def demo_sent_kinds(user_id: int) -> set[str]:
    """Какие виды демо уже отправлялись пользователю.

    Используем для ограничения бесплатных повторных отправок.
    """
    with db() as conn:
        rows = conn.execute(
            "SELECT DISTINCT kind FROM demo_events WHERE user_id=?",
            (int(user_id),),
        ).fetchall()
    out: set[str] = set()
    for r in rows:
        if not r:
            continue
        k = (r["kind"] if "kind" in r.keys() else None)
        if k:
            out.add(str(k))
    return out


def demo_summary() -> dict:
    with db() as conn:
        counts = conn.execute("""
            SELECT COUNT(CASE WHEN kind='work' THEN 1 END) AS sent_work,
                   COUNT(CASE WHEN kind='home' THEN 1 END) AS sent_home,
                   COUNT(CASE WHEN kind='work' AND ack_at_utc>=sent_at_utc THEN 1 END) AS ack_work,
                   COUNT(CASE WHEN kind='home' AND ack_at_utc>=sent_at_utc THEN 1 END) AS ack_home,
                   AVG(CASE WHEN ack_at_utc>=sent_at_utc AND ack_delay_sec>=0 THEN ack_delay_sec END) AS avg_delay
            FROM demo_events WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?
        """, SYNTHETIC_USER_ID_RANGE).fetchone()
        both = conn.execute("""
            SELECT COUNT(*) c FROM (
                SELECT user_id FROM demo_events
                WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND ack_at_utc>=sent_at_utc
                GROUP BY user_id
                HAVING SUM(CASE WHEN kind='work' THEN 1 ELSE 0 END) > 0
                   AND SUM(CASE WHEN kind='home' THEN 1 ELSE 0 END) > 0
            ) AS acknowledged
        """, SYNTHETIC_USER_ID_RANGE).fetchone()["c"]
        sent_work, sent_home = counts["sent_work"], counts["sent_home"]
        ack_work, ack_home = counts["ack_work"], counts["ack_home"]
        avg_delay = counts["avg_delay"]

    return {
        "sent_work": int(sent_work),
        "sent_home": int(sent_home),
        "ack_work": int(ack_work),
        "ack_home": int(ack_home),
        "both_acked_users": int(both),
        "avg_ack_delay_sec": int(avg_delay) if avg_delay is not None else None,
    }


def demo_summary_for_range(start_utc: str, end_utc: str) -> dict:
    """Delivery and confirmations are separate event clocks, both [start,end)."""
    with db() as conn:
        row = conn.execute("""
            WITH observations AS (
                SELECT *,
                       CASE WHEN sent_at_utc>=? AND sent_at_utc<? THEN 1 ELSE 0 END AS delivered,
                       CASE WHEN ack_at_utc>=sent_at_utc AND ack_at_utc>=? AND ack_at_utc<? THEN 1 ELSE 0 END AS confirmed
                FROM demo_events WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?
            )
            SELECT COUNT(CASE WHEN kind='work' AND delivered=1 THEN 1 END) AS sent_work,
                   COUNT(CASE WHEN kind='home' AND delivered=1 THEN 1 END) AS sent_home,
                   COUNT(CASE WHEN kind='work' AND confirmed=1 THEN 1 END) AS ack_work,
                   COUNT(CASE WHEN kind='home' AND confirmed=1 THEN 1 END) AS ack_home,
                   COUNT(DISTINCT CASE WHEN delivered=1 THEN user_id END) AS uniq_users,
                   SUM(CASE WHEN delivered=1 THEN COALESCE(voice_duration_sec,0) ELSE 0 END) AS dur_sum
            FROM observations
        """, (start_utc, end_utc, start_utc, end_utc, *SYNTHETIC_USER_ID_RANGE)).fetchone()
        sent_work, sent_home = row["sent_work"], row["sent_home"]
        ack_work, ack_home = row["ack_work"], row["ack_home"]
        uniq_users, dur_sum = row["uniq_users"], row["dur_sum"]

    return {
        "uniq_users": int(uniq_users),
        "sent_work": int(sent_work),
        "sent_home": int(sent_home),
        "ack_work": int(ack_work),
        "ack_home": int(ack_home),
        "duration_sum_sec": int(dur_sum) if dur_sum is not None else 0,
    }


def demo_listen_distribution() -> dict:
    """Сколько пользователей отметили 0/1/2 демо (по ack_at_utc и kind)."""

    with db() as conn:
        rows = conn.execute(
            """
            SELECT user_id, COUNT(DISTINCT kind) k
            FROM demo_events
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND ack_at_utc>=sent_at_utc
            GROUP BY user_id
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchall()

        one = 0
        two = 0
        for r in rows:
            k = int(r["k"])
            if k >= 2:
                two += 1
            elif k == 1:
                one += 1

        sent_users = conn.execute("SELECT COUNT(DISTINCT user_id) c FROM demo_events WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?", SYNTHETIC_USER_ID_RANGE).fetchone()["c"]
        ack_users = conn.execute(
            "SELECT COUNT(DISTINCT user_id) c FROM demo_events WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND ack_at_utc>=sent_at_utc", SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]

    return {
        "sent_users": int(sent_users),
        "acked_users": int(ack_users),
        "acked_one": int(one),
        "acked_two": int(two),
    }


def demo_user_breakdown(limit: int = 25) -> list[dict]:
    """Топ пользователей по сумме длительностей демо (duration по метаданным аудио)."""

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 25
    limit = max(1, min(limit, 100))

    with db() as conn:
        rows = conn.execute(
            """
            SELECT user_id,
                   COUNT(*) sent,
                   SUM(CASE WHEN ack_at_utc>=sent_at_utc THEN 1 ELSE 0 END) ack,
                   AVG(CASE WHEN ack_at_utc>=sent_at_utc AND ack_delay_sec>=0 THEN ack_delay_sec END) avg_delay,
                   SUM(COALESCE(voice_duration_sec,0)) dur,
                   MIN(sent_at_utc) first_sent,
                   MAX(sent_at_utc) last_sent
            FROM demo_events
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?
            GROUP BY user_id
            ORDER BY dur DESC, sent DESC
            LIMIT ?
            """,
            (*SYNTHETIC_USER_ID_RANGE, limit),
        ).fetchall()

    out = []
    for r in rows:
        out.append(
            {
                "user_id": int(r["user_id"]),
                "sent": int(r["sent"]),
                "ack": int(r["ack"]),
                "dur_sec": int(r["dur"] or 0),
                "avg_ack_delay_sec": int(r["avg_delay"]) if r["avg_delay"] is not None else None,
                "first_sent": r["first_sent"],
                "last_sent": r["last_sent"],
            }
        )
    return out


def today_range_utc(tz_name: str) -> tuple[str, str]:
    tz = ZoneInfo(tz_name)
    now_tz = datetime.now(tz)
    start_tz = now_tz.replace(hour=0, minute=0, second=0, microsecond=0)
    end_tz = start_tz + timedelta(days=1)
    start_utc = start_tz.astimezone(ZoneInfo("UTC")).isoformat()
    end_utc = end_tz.astimezone(ZoneInfo("UTC")).isoformat()
    return start_utc, end_utc
