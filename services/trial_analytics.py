from __future__ import annotations

"""Try-before-buy outcome analytics.

This module derives trial quality from existing canonical tables instead of
creating a second funnel state machine.  It intentionally reads from:
- demo_events: free demo delivery/ack ledger;
- mood_sessions: pre/post outcome evidence for source='demo';
- events/payments: conversion evidence already emitted by the bot.
"""

from typing import Any

from services.db import db
from services.probe_ledger import SYNTHETIC_USER_ID_RANGE


def _pct(part: int, whole: int) -> float | None:
    if whole <= 0:
        return None
    return round(float(part) * 100.0 / float(whole), 1)


def trial_outcome_summary() -> dict[str, Any]:
    """Return aggregate outcome quality for free demo sessions.

    Positive/neutral/negative are based on the user's own pre/post scores:
    delta = post_score - pre_score.
    """

    with db() as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS c FROM mood_sessions WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo'", SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        with_pre = conn.execute(
            "SELECT COUNT(*) AS c FROM mood_sessions WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL", SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        completed = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL AND post_score IS NOT NULL
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        positive = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL AND post_score IS NOT NULL
              AND (post_score - pre_score) > 0
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        neutral = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL AND post_score IS NOT NULL
              AND (post_score - pre_score) = 0
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        negative = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL AND post_score IS NOT NULL
              AND (post_score - pre_score) < 0
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchone()["c"]
        avg_delta = conn.execute(
            """
            SELECT AVG(post_score - pre_score) AS a
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo' AND pre_score IS NOT NULL AND post_score IS NOT NULL
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchone()["a"]

        by_kind_rows = conn.execute(
            """
            SELECT kind,
                   COUNT(*) AS total,
                   SUM(CASE WHEN pre_score IS NOT NULL THEN 1 ELSE 0 END) AS with_pre,
                   SUM(CASE WHEN pre_score IS NOT NULL AND post_score IS NOT NULL THEN 1 ELSE 0 END) AS completed,
                   SUM(CASE WHEN pre_score IS NOT NULL AND post_score IS NOT NULL AND (post_score - pre_score) > 0 THEN 1 ELSE 0 END) AS positive,
                   SUM(CASE WHEN pre_score IS NOT NULL AND post_score IS NOT NULL AND (post_score - pre_score) = 0 THEN 1 ELSE 0 END) AS neutral,
                   SUM(CASE WHEN pre_score IS NOT NULL AND post_score IS NOT NULL AND (post_score - pre_score) < 0 THEN 1 ELSE 0 END) AS negative,
                   AVG(CASE WHEN pre_score IS NOT NULL AND post_score IS NOT NULL THEN (post_score - pre_score) END) AS avg_delta
            FROM mood_sessions
            WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ? AND source='demo'
            GROUP BY kind
            """, SYNTHETIC_USER_ID_RANGE
        ).fetchall()

    by_kind: dict[str, dict[str, Any]] = {}
    for row in by_kind_rows:
        kind = str(row["kind"] or "unknown")
        kind_total = int(row["total"] or 0)
        kind_completed = int(row["completed"] or 0)
        kind_positive = int(row["positive"] or 0)
        by_kind[kind] = {
            "total": kind_total,
            "with_pre": int(row["with_pre"] or 0),
            "completed": kind_completed,
            "positive": kind_positive,
            "neutral": int(row["neutral"] or 0),
            "negative": int(row["negative"] or 0),
            "avg_delta": round(float(row["avg_delta"]), 2) if row["avg_delta"] is not None else None,
            "completion_pct": _pct(kind_completed, kind_total),
            "positive_pct": _pct(kind_positive, kind_completed),
        }

    total_i = int(total or 0)
    completed_i = int(completed or 0)
    positive_i = int(positive or 0)
    return {
        "total_sessions": total_i,
        "with_pre": int(with_pre or 0),
        "completed": completed_i,
        "positive": positive_i,
        "neutral": int(neutral or 0),
        "negative": int(negative or 0),
        "avg_delta": round(float(avg_delta), 2) if avg_delta is not None else None,
        "completion_pct": _pct(completed_i, total_i),
        "positive_pct": _pct(positive_i, completed_i),
        "by_kind": by_kind,
    }


def trial_latest_outcome(user_id: int) -> dict[str, Any] | None:
    """Return latest completed demo mood outcome for a user."""

    with db() as conn:
        row = conn.execute(
            """
            SELECT id, kind, pre_score, post_score, created_at_utc, updated_at_utc
            FROM mood_sessions
            WHERE user_id=? AND source='demo'
              AND pre_score IS NOT NULL AND post_score IS NOT NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (int(user_id),),
        ).fetchone()
    if not row:
        return None
    pre = int(row["pre_score"])
    post = int(row["post_score"])
    delta = post - pre
    if delta > 0:
        quality = "positive"
    elif delta < 0:
        quality = "negative"
    else:
        quality = "neutral"
    return {
        "session_id": int(row["id"]),
        "kind": str(row["kind"] or ""),
        "pre": pre,
        "post": post,
        "delta": delta,
        "quality": quality,
        "created_at_utc": row["created_at_utc"],
        "updated_at_utc": row["updated_at_utc"],
    }


def trial_conversion_summary() -> dict[str, Any]:
    """Observed lifetime demo cohort, never an attribution/causality claim.

    Only actual delivery is the denominator. Payments must be confirmed grants
    after that delivery; unrelated/pre-demo purchases are not trial conversion.
    Mood/ack evidence remains the existing internal read-only owner.
    """
    with db() as conn:
        row = conn.execute("""
            WITH demos AS (
                SELECT user_id, MIN(sent_at_utc) AS first_demo,
                       MIN(CASE WHEN ack_at_utc>=sent_at_utc THEN ack_at_utc END) AS first_ack
                FROM demo_events WHERE user_id<>0 AND user_id NOT BETWEEN ? AND ?
                GROUP BY user_id
            ), outcomes AS (
                SELECT m.user_id, MIN(m.updated_at_utc) AS first_outcome,
                       MAX(CASE WHEN m.post_score>m.pre_score THEN 1 ELSE 0 END) AS positive
                FROM mood_sessions m JOIN demos d ON m.user_id=d.user_id
                WHERE m.source='demo' AND m.pre_score IS NOT NULL AND m.post_score IS NOT NULL
                  AND m.updated_at_utc>=d.first_demo
                GROUP BY m.user_id
            ), grants AS (
                SELECT p.user_id, MAX(p.created_at) AS latest_paid
                FROM payment_token_grants p JOIN demos d ON p.user_id=d.user_id
                GROUP BY p.user_id
            ), payments AS (
                SELECT d.first_ack, o.first_outcome, COALESCE(o.positive,0) AS positive,
                       CASE WHEN g.latest_paid>=d.first_demo THEN 1 ELSE 0 END AS paid,
                       CASE WHEN g.latest_paid>=o.first_outcome THEN 1 ELSE 0 END AS paid_after_outcome
                FROM demos d
                LEFT JOIN outcomes o ON d.user_id=o.user_id
                LEFT JOIN grants g ON d.user_id=g.user_id
            )
            SELECT COUNT(*) AS demo_users,
                   COUNT(first_ack) AS ack_users,
                   COUNT(first_outcome) AS outcome_users,
                   COUNT(CASE WHEN first_outcome>=first_ack THEN 1 END) AS outcome_after_ack,
                   COALESCE(SUM(positive),0) AS positive_users,
                   COALESCE(SUM(paid),0) AS paid_users,
                   COALESCE(SUM(paid_after_outcome),0) AS paid_after_outcome
            FROM payments
        """, SYNTHETIC_USER_ID_RANGE).fetchone()
    demo_i, ack_i, outcome_i = int(row["demo_users"]), int(row["ack_users"]), int(row["outcome_users"])
    positive_i, paid_i = int(row["positive_users"]), int(row["paid_users"])
    return {
        "demo_users": demo_i,
        "ack_users": ack_i,
        "outcome_users": outcome_i,
        "positive_users": positive_i,
        "paid_users": paid_i,
        "ack_from_demo_pct": _pct(ack_i, demo_i),
        "outcome_from_ack_pct": _pct(int(row["outcome_after_ack"]), ack_i),
        "positive_from_outcome_pct": _pct(positive_i, outcome_i),
        "paid_from_demo_pct": _pct(paid_i, demo_i),
        "paid_from_outcome_pct": _pct(int(row["paid_after_outcome"]), outcome_i),
    }
