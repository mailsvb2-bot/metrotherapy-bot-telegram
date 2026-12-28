from __future__ import annotations

import csv
import io
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from services.db import db
from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN

_PERIOD_DAYS: dict[str, int | None] = {"today": 0, "week": 7, "month": 30, "all": None}


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def _period_start(period: str) -> str | None:
    period = (period or "today").strip().lower()
    if period == "today":
        now = _utc_now()
        return datetime(now.year, now.month, now.day, tzinfo=timezone.utc).isoformat()
    days = _PERIOD_DAYS.get(period)
    if days is None:
        return None
    return (_utc_now() - timedelta(days=int(days))).isoformat()


def _rowdict(row: Any | None) -> dict[str, Any] | None:
    if row is None:
        return None
    if isinstance(row, dict):
        return dict(row)
    try:
        return dict(row)
    except TypeError:
        return None
    except ValueError:
        return None


def _rows(rows: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows or []:
        item = _rowdict(row)
        if item is not None:
            out.append(item)
    return out


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except TypeError:
        return 0
    except ValueError:
        return 0


def _amount_rub(amount_minor: Any, currency: Any = "RUB") -> str:
    if str(currency or "").upper() == "XTR":
        return f"{_safe_int(amount_minor)} XTR"
    if str(currency or "").upper() == "RUB":
        amount = _safe_int(amount_minor)
        return f"{amount // 100}.{amount % 100:02d} RUB"
    return f"{_safe_int(amount_minor)} {currency or 'неизвестная валюта'} (единиц провайдера)"


def _where_period(period: str, alias: str = "p") -> tuple[str, list[Any]]:
    start = _period_start(period)
    if start:
        return f"WHERE COALESCE({alias}.created_at, '') >= ?", [start]
    return "", []


def ad_spend_summary(*, limit: int = 20) -> dict[str, Any]:
    """Return manual acquisition spend recorded through admin ad links.

    This intentionally reuses admin_ad_links.ad_spend instead of creating a second
    shadow source for ad budgets. Values are plain strings because the admin can
    enter human labels like "340rub" or "340 RUB"; numeric normalization can be
    added later behind a migration when we need strict accounting.
    """
    with db() as conn:
        try:
            rows = _rows(conn.execute(
                """
                SELECT source, campaign, creative, ad_spend, start_payload, url, created_at
                FROM admin_ad_links
                ORDER BY id DESC
                LIMIT ?
                """.strip(),
                (int(limit),),
            ).fetchall())
        except sqlite3.Error:
            rows = []
    filled = [r for r in rows if str(r.get("ad_spend") or "").strip()]
    missing = [r for r in rows if not str(r.get("ad_spend") or "").strip()]
    return {"ok": True, "rows": rows, "with_spend": len(filled), "without_spend": len(missing)}


def format_ad_spend_summary(report: dict[str, Any]) -> str:
    rows = report.get("rows") or []
    lines = [
        "📣 Расходы на рекламу",
        "",
        f"Ссылок с указанным расходом: {report.get('with_spend', 0)}",
        f"Ссылок без расхода: {report.get('without_spend', 0)}",
        "",
    ]
    if not rows:
        lines.append("Пока рекламных ссылок нет. Создайте ссылку в разделе «Рекламные ссылки»." )
        return "\n".join(lines)
    lines.append("Последние кампании:")
    for row in rows[:10]:
        lines.append(
            f"• {row.get('source')} / {row.get('campaign')} / {row.get('creative')} — расход: {row.get('ad_spend') or 'не указан'}"
        )
    lines.append("")
    lines.append("Чтобы расход попал в путь до оплаты, создавайте рекламную ссылку с расходом в названии/параметре." )
    return "\n".join(lines)


def read_payment_evidence_in_conn(conn: Any, *, start: str | None, limit: int = 20) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """One read-only projection of provider payment and completed fulfillment facts.

    RUB is minor units; Telegram Stars are whole XTR units, never rubles.
    A paid package may already be consumed, or be a gift awaiting redemption.
    Neither an active nor an expired legacy subscription proves fulfillment.
    The existing payment processor records completion for both providers.
    """
    params: list[Any] = [SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX, start or "", start or "", "refund%"]
    query = """
        WITH normalized AS (
            SELECT p.id,p.user_id,p.amount,p.created_at,
                   UPPER(TRIM(COALESCE(p.currency,''))) AS currency,
                   LOWER(TRIM(COALESCE(p.provider_status,''))) AS provider_status,
                   LOWER(TRIM(COALESCE(p.processing_status,''))) AS processing_status,
                   p.side_effects_done_at_utc,p.problem
            FROM payments p
            WHERE p.user_id NOT BETWEEN ? AND ? AND (?='' OR COALESCE(p.created_at,'')>=?)
        ), classified AS (
            SELECT *,
                CASE
                    WHEN provider_status='refunded' OR processing_status='refunded' THEN 'excluded'
                    WHEN processing_status LIKE ? THEN 'refund_review'
                    WHEN provider_status IN ('succeeded','paid','success','captured')
                         AND amount>0 AND currency IN ('RUB','XTR') THEN 'confirmed'
                    WHEN provider_status IN ('canceled','cancelled','failed','waiting_for_capture','pending','created','expired') THEN 'excluded'
                    ELSE 'unverified'
                END AS category,
                CASE WHEN processing_status='side_effects_done'
                      AND COALESCE(side_effects_done_at_utc,'')<>''
                      AND COALESCE(problem,'')='' THEN 1 ELSE 0 END AS fulfillment_done
            FROM normalized
        ), summary AS (
            SELECT COUNT(CASE WHEN category='confirmed' THEN 1 END) AS payments,
                COUNT(DISTINCT CASE WHEN category='confirmed' THEN user_id END) AS paid_users,
                COUNT(DISTINCT CASE WHEN category='confirmed' AND currency='RUB' THEN user_id END) AS rub_paid_users,
                COALESCE(SUM(CASE WHEN category='confirmed' AND currency='RUB' THEN amount ELSE 0 END),0) AS revenue_minor,
                COALESCE(SUM(CASE WHEN category='confirmed' AND currency='XTR' THEN amount ELSE 0 END),0) AS stars_units,
                COUNT(CASE WHEN category='refund_review' THEN 1 END) AS refund_review_count,
                COUNT(CASE WHEN category='unverified' THEN 1 END) AS unverified_count,
                COUNT(CASE WHEN category='confirmed' AND fulfillment_done=0 THEN 1 END) AS fulfillment_review_count
            FROM classified
        ), review AS (
            SELECT c.id,c.user_id,c.amount,c.currency,c.created_at,c.provider_status,c.processing_status,
                   u.username,u.first_name
            FROM classified c LEFT JOIN users u ON u.user_id=c.user_id
            WHERE c.category='confirmed' AND c.fulfillment_done=0
            ORDER BY c.id DESC LIMIT ?
        )
        SELECT summary.*, review.id AS alert_id, review.user_id, review.amount, review.currency AS alert_currency,
               review.created_at, review.provider_status, review.processing_status, review.username, review.first_name
        FROM summary LEFT JOIN review ON 1=1 ORDER BY review.id DESC
    """
    params.append(max(1, min(int(limit), 100)))
    rows = _rows(conn.execute(query, tuple(params)).fetchall())
    if not rows:
        raise sqlite3.DatabaseError("payment evidence query returned no aggregate")
    summary: dict[str, Any] = {k: _safe_int(rows[0].get(k)) for k in (
        "payments","paid_users","rub_paid_users","revenue_minor","stars_units",
        "refund_review_count","unverified_count","fulfillment_review_count",
    )}
    summary["status_source"] = "provider_status"
    summary["currency"] = "RUB"
    summary["evidence_available"] = True
    from services.growth_unit_economics import read_commercial_economics_in_conn

    summary["commercial_economics"] = read_commercial_economics_in_conn(conn, start=start)
    alerts = [{**{k: row[k] for k in ("user_id", "amount", "created_at", "provider_status", "processing_status", "username", "first_name")},
               "id": row["alert_id"], "currency": row["alert_currency"]} for row in rows if row["alert_id"] is not None]
    return summary, alerts


def access_alerts(*, limit: int = 20) -> list[dict[str, Any]] | None:
    try:
        with db() as conn:
            _, rows = read_payment_evidence_in_conn(conn, start=None, limit=limit)
            return rows
    except (sqlite3.Error, OSError):
        return None


def format_access_alerts(rows: list[dict[str, Any]] | None) -> str:
    if rows is None:
        return "⚠️ Данные о выполнении оплаченных покупок недоступны; состояние неизвестно."
    if not rows:
        return "✅ Не найдено подтверждённых оплат с неподтверждённым выполнением покупки."
    lines = [
        "🚨 Деньги есть — выполнение покупки требует сверки",
        "",
        "Проверьте подтверждение выдачи пакета, подарка или услуги; отсутствие активной подписки само по себе не ошибка.",
        "",
    ]
    for row in rows[:20]:
        user = " ".join(x for x in [str(row.get("first_name") or "").strip(), ("@" + str(row.get("username"))) if row.get("username") else ""] if x) or f"user_id {row.get('user_id')}"
        lines.append(f"• Оплата #{row.get('id')} — {user} — {_amount_rub(row.get('amount'), row.get('currency'))} — {row.get('created_at') or '-'}")
    return "\n".join(lines)


def money_csv(period: str = "today", *, limit: int = 500) -> str:
    period = (period or "today").strip().lower()
    if period not in _PERIOD_DAYS:
        period = "today"
    start = _period_start(period)
    if start:
        sql = """
            SELECT p.id, p.user_id, p.amount, p.currency, p.created_at, p.provider_status,
                   u.username, u.first_name,
                   s.scope, s.plan_type, s.status AS subscription_status
            FROM payments p
            LEFT JOIN users u ON u.user_id = p.user_id
            LEFT JOIN subscriptions s ON s.user_id = p.user_id
            WHERE p.user_id IS NOT NULL AND COALESCE(p.created_at, '') >= ?
            ORDER BY p.id DESC
            LIMIT ?
        """.strip()
        params = (start, int(limit))
    else:
        sql = """
            SELECT p.id, p.user_id, p.amount, p.currency, p.created_at, p.provider_status,
                   u.username, u.first_name,
                   s.scope, s.plan_type, s.status AS subscription_status
            FROM payments p
            LEFT JOIN users u ON u.user_id = p.user_id
            LEFT JOIN subscriptions s ON s.user_id = p.user_id
            WHERE p.user_id IS NOT NULL
            ORDER BY p.id DESC
            LIMIT ?
        """.strip()
        params = (int(limit),)
    with db() as conn:
        rows = _rows(conn.execute(sql, params).fetchall())
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=[
        "payment_id", "user_id", "client", "amount", "currency", "paid_at", "payment_status", "subscription_status", "scope", "plan_type",
    ])
    writer.writeheader()
    for row in rows:
        client = " ".join(x for x in [str(row.get("first_name") or "").strip(), ("@" + str(row.get("username"))) if row.get("username") else ""] if x)
        writer.writerow({
            "payment_id": row.get("id"),
            "user_id": row.get("user_id"),
            "client": client,
            "amount": _safe_int(row.get("amount")) / 100 if str(row.get("currency") or "").upper() == "RUB" else _safe_int(row.get("amount")),
            "currency": row.get("currency") or "UNKNOWN",
            "paid_at": row.get("created_at") or "",
            "payment_status": row.get("provider_status") or "",
            "subscription_status": row.get("subscription_status") or "",
            "scope": row.get("scope") or "",
            "plan_type": row.get("plan_type") or "",
        })
    return out.getvalue()


def full_growth_summary(period: str = "today") -> dict[str, Any]:
    return {
        "ok": True,
        "period": period,
        "ad_spend": ad_spend_summary(),
        "access_alerts": access_alerts(),
        "csv": money_csv(period),
    }
