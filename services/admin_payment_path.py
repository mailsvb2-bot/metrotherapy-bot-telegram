from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

from services.commercial_funnel_contract import PAYMENT_PATH_STEP_NAMES as _STEP_NAMES
from services.db import db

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


def _parse_dt(value: Any) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _short_dt(value: Any) -> str:
    dt = _parse_dt(value)
    return dt.strftime("%d.%m %H:%M") if dt else "—"


def _human_delta(start: Any, end: Any) -> str:
    a = _parse_dt(start)
    b = _parse_dt(end)
    if not a or not b:
        return "не посчитано"
    seconds = max(int((b - a).total_seconds()), 0)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days} д. {hours} ч."
    if hours:
        return f"{hours} ч. {minutes} мин."
    return f"{minutes} мин."


def _amount_rub(amount_minor: Any, currency: Any = "RUB") -> str:
    if type(amount_minor) is not int:
        return "не подтверждено"
    currency = str(currency or "UNKNOWN").upper()
    if currency == "RUB":
        sign = "-" if amount_minor < 0 else ""
        rubles, kopecks = divmod(abs(amount_minor), 100)
        return f"{sign}{rubles}.{kopecks:02d} RUB"
    return f"{amount_minor} XTR" if currency == "XTR" else "неизвестная валюта"


def _meta_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _event_time(events: list[dict[str, Any]], names: tuple[str, ...]) -> str:
    allowed = set(names)
    for event in events:
        name = str(event.get("name") or event.get("event") or "").strip()
        if name in allowed:
            return str(event.get("created_at") or "")
    return ""


def safe_historical_attribution(meta: dict[str, Any]) -> dict[str, str]:
    """Legacy ad-link slug labels only, not arbitrary URLs, tokens or bodies."""
    import re

    def label(value: Any) -> str:
        if type(value) not in (str, int):
            return "не подключено"
        token = str(value).strip()
        if (not re.fullmatch(r"[a-z0-9а-яё_-]{1,48}", token, flags=re.IGNORECASE)
                or re.match(r"(?:acq|bridge|gift|ref|token|secret|password|yclid|vkclid|gclid)_", token, re.IGNORECASE)
                or sum(char.isdigit() for char in token) >= 7
                or (len(token) >= 24 and re.fullmatch(r"[a-f0-9]+", token, re.IGNORECASE))):
            return "не подключено"
        return token

    cost = meta.get("ad_spend") or meta.get("cost")
    cost_text = str(cost).strip() if type(cost) in (str, int) else ""
    if not re.fullmatch(r"\d{1,8}(?:[.,]\d{1,2})? ?(?:rub|руб\.?|₽|xtr)?", cost_text, re.IGNORECASE):
        cost_text = "не подключено"
    return {
        "source": label(meta.get("utm_source") or meta.get("source")),
        "campaign": label(meta.get("utm_campaign") or meta.get("campaign")),
        "creative": label(meta.get("utm_creative") or meta.get("creative") or meta.get("utm_content")),
        "ad_spend": cost_text,
    }


def _attribution(events: list[dict[str, Any]]) -> dict[str, str]:
    for event in events:
        meta = _meta_dict(event.get("meta") or "{}")
        if any(k in meta for k in ("utm_source", "source", "utm_campaign", "campaign", "utm_creative", "creative", "utm_content", "ad_spend", "cost")):
            return safe_historical_attribution(meta)
    return safe_historical_attribution({})


def _payment_where(period: str) -> tuple[str, list[Any]]:
    start = _period_start(period)
    if start:
        return "WHERE COALESCE(p.created_at, '') >= ?", [start]
    return "", []


def verified_payment_entry_in_conn(conn: Any, payment: dict[str, Any]) -> dict[str, str] | None:
    """Read exact existing local payment conversion receipt, not first touch."""
    import re
    from hashlib import sha256
    from services.migrations._helpers import table_exists
    from services.growth_conversion_event_bridge import _unique_entry_choice
    from services.growth_conversion_event_bridge_core import trusted_start_attribution
    from services.growth_conversion_hub_core import normalize_attribution
    from services.acquisition_attribution import registered_acquisition_dimensions

    user_id = payment.get("user_id")
    amount = payment.get("amount")
    currency = payment.get("currency")
    status = str(payment.get("provider_status") or "").lower()
    if (type(user_id) is not int or user_id <= 0 or type(amount) is not int or amount <= 0
            or status not in {"succeeded", "paid", "success", "captured", "refunded"}):
        return None
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(payments)").fetchall()}
    if not {"telegram_charge_id", "provider_charge_id", "side_effects_done_at_utc"} <= cols:
        return None
    identity = conn.execute(
        """SELECT telegram_charge_id,provider_charge_id,side_effects_done_at_utc
           FROM payments WHERE id=? AND user_id=? AND amount=? AND currency=?""",
        (payment.get("id"), user_id, amount, currency),
    ).fetchone()
    if not identity or not identity[2]:
        return None
    tg, pid = str(identity[0] or ""), str(identity[1] or "")
    if currency == "RUB" and pid and tg == "yookassa:" + pid:
        provider, external = "yookassa", pid
    elif currency == "XTR" and tg and not tg.startswith("yookassa:"):
        provider, external = "telegram_stars", "xtr:" + sha256(tg.encode("utf-8")).hexdigest()
    else:
        return None
    if not table_exists(conn, "growth_conversion_outbox"):
        return None
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(growth_conversion_outbox)").fetchall()}
    if not {"measurement_scope", "measurement_receipt", "attribution_json", "source_platform", "external_event_id",
            "user_id", "amount_minor", "currency", "conversion_type", "mode", "status", "dispatch_allowed"} <= cols:
        return None
    if not {"id", "user_id", "name", "source", "meta", "correlation_id"} <= {
        str(row[1]) for row in conn.execute("PRAGMA table_info(events)").fetchall()
    }:
        return None
    rows = conn.execute(
        """SELECT attribution_json,measurement_receipt FROM growth_conversion_outbox
           WHERE user_id=? AND source_platform=? AND external_event_id=? AND amount_minor=? AND currency=?
           AND conversion_type IN ('payment_success','gift_paid') AND mode='dry_run' AND status='planned'
           AND dispatch_allowed=0 AND measurement_scope='first_party_link_v2' LIMIT 2""",
        (user_id, provider, external, amount, currency),
    ).fetchall()
    if len(rows) != 1:
        return None
    receipt = str(rows[0][1] or "")
    if not re.fullmatch(r"growth-measurement:[a-f0-9]{64}", receipt):
        return None
    starts = _rows(conn.execute(
        """SELECT id,user_id,source,meta,correlation_id FROM events WHERE user_id=?
           AND name='funnel_start_command' AND correlation_id=? LIMIT 2""", (user_id, receipt),
    ).fetchall())
    if len(starts) != 1 or not _unique_entry_choice(conn, starts[0]):
        return None
    entry = starts[0]
    if conn.execute(
        """SELECT 1 FROM events WHERE user_id=? AND id>? AND
           (name='growth_measurement_withdrawn' OR (name='funnel_start_command' AND source=? AND meta LIKE ?)) LIMIT 1""",
        (user_id, entry["id"], entry["source"], '%"measurement_declined"%'),
    ).fetchone():
        return None
    proof = trusted_start_attribution(entry["meta"], source=entry["source"], correlation_id=receipt)
    if proof.get("measurement_receipt") != receipt or normalize_attribution(proof) != _meta_dict(rows[0][0]):
        return None
    meta = _meta_dict(entry["meta"])
    return {**registered_acquisition_dimensions(meta, actual_messenger=entry["source"]),
            "entry_kind": "direct_bot" if meta.get("entry_kind") == "direct_bot" else "site_choice"}


def format_verified_payment_entry(entry: dict[str, str] | None) -> str:
    if entry is None:
        return "Связь конкретной оплаты с рекламным входом: не подтверждена."
    route = "прямой вход в бот, без сайта" if entry["entry_kind"] == "direct_bot" else "выбор мессенджера через сайт"
    return (f"Подтверждена локальная связь оплаты: {route}; "
            f"{entry['ad_provider']} → {entry['ad_placement']} → {entry['destination_messenger']}; "
            f"кампания {entry['campaign_id']}, креатив {entry['creative_id']}. Не доказательство показа или рекламного расхода.")


def _path_row(payment: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    paid_at = str(payment.get("created_at") or payment.get("paid_at") or "")
    start_at = _event_time(events, _STEP_NAMES["start"]) or str(payment.get("joined_at") or "")
    demo_at = _event_time(events, _STEP_NAMES["demo"])
    listened_at = _event_time(events, _STEP_NAMES["listened"])
    offer_at = _event_time(events, _STEP_NAMES["offer"])
    pay_click_at = _event_time(events, _STEP_NAMES["pay_click"])
    paid_event_at = _event_time(events, _STEP_NAMES["paid"]) or paid_at
    username = f"@{payment.get('username')}" if payment.get("username") else ""
    name = " ".join(x for x in [str(payment.get("first_name") or "").strip(), username] if x).strip()
    return {
        "payment_id": _safe_int(payment.get("id")),
        "user_id": _safe_int(payment.get("user_id")),
        "client": name or f"user_id {payment.get('user_id')}",
        "amount": _amount_rub(payment.get("amount"), payment.get("currency")),
        "status": payment.get("provider_status") or "получена",
        "attribution": _attribution(events),
        "start_at": start_at,
        "demo_at": demo_at,
        "listened_at": listened_at,
        "offer_at": offer_at,
        "pay_click_at": pay_click_at,
        "paid_at": paid_event_at,
        "time_to_payment": _human_delta(start_at, paid_event_at),
    }


def payment_path_report(period: str = "today", *, limit: int = 10) -> dict[str, Any]:
    period = (period or "today").strip().lower()
    if period not in _PERIOD_DAYS:
        period = "today"
    start = _period_start(period)

    if start:
        total_sql = (
            "SELECT COUNT(1) AS n "
            "FROM payments p WHERE p.user_id IS NOT NULL AND COALESCE(p.created_at, '') >= ?"
        )
        payments_sql = """
            SELECT p.id, p.user_id, p.amount, p.currency, p.created_at, p.provider_status,
                   u.username, u.first_name, u.joined_at
            FROM payments p
            LEFT JOIN users u ON u.user_id = p.user_id
            WHERE p.user_id IS NOT NULL AND COALESCE(p.created_at, '') >= ?
            ORDER BY p.id DESC
            LIMIT ?
        """.strip()
        total_params: tuple[Any, ...] = (start,)
        payments_params: tuple[Any, ...] = (start, int(limit))
    else:
        total_sql = "SELECT COUNT(1) AS n FROM payments p WHERE p.user_id IS NOT NULL"
        payments_sql = """
            SELECT p.id, p.user_id, p.amount, p.currency, p.created_at, p.provider_status,
                   u.username, u.first_name, u.joined_at
            FROM payments p
            LEFT JOIN users u ON u.user_id = p.user_id
            WHERE p.user_id IS NOT NULL
            ORDER BY p.id DESC
            LIMIT ?
        """.strip()
        total_params = ()
        payments_params = (int(limit),)

    with db() as conn:
        from services.growth_unit_economics import read_commercial_economics_in_conn

        economics = read_commercial_economics_in_conn(conn, start=start)
        total = _rowdict(conn.execute(total_sql, total_params).fetchone()) or {}
        payments = _rows(conn.execute(payments_sql, payments_params).fetchall())
        rows: list[dict[str, Any]] = []
        for payment in payments:
            user_id = _safe_int(payment.get("user_id"))
            paid_at = str(payment.get("created_at") or "")
            events = _rows(conn.execute(
                """
                SELECT name, meta, created_at
                FROM events
                WHERE user_id=? AND (COALESCE(created_at, '') <= ? OR ? = '')
                ORDER BY COALESCE(created_at, '') ASC, id ASC
                LIMIT 80
                """.strip(),
                (user_id, paid_at, paid_at),
            ).fetchall()) if user_id else []
            rows.append({**_path_row(payment, events), "verified_entry": verified_payment_entry_in_conn(conn, payment)})
    return {"period": period, "count": _safe_int(total.get("n")), "amount": None,
            "commercial_economics": economics, "rows": rows}


def format_payment_path_report(report: dict[str, Any]) -> str:
    labels = {"today": "сегодня", "week": "за 7 дней", "month": "за 30 дней", "all": "за всё время"}
    period = str(report.get("period") or "today")
    rows = report.get("rows") or []
    lines = [
        f"📉 Путь до оплаты — {labels.get(period, period)}",
        "",
        f"Записей об оплатах: {report.get('count', 0)}",
        "Подтверждённые денежные факты (по валютам):",
        "",
    ]
    from services.admin_commercial_economics_view import format_commercial_economics

    lines.extend(format_commercial_economics(report.get("commercial_economics"), compact=True))
    if not rows:
        lines.append("Записей об оплатах за этот период пока нет. Когда появятся оплаты, здесь будет путь каждого клиента: источник → демо → предложение → клик оплаты → оплата.")
        return "\n".join(lines)
    lines.append("Последние записи платёжного реестра (статусы нужно учитывать):")
    for row in rows[:10]:
        attr = row.get("attribution") or {}
        path = " → ".join([
            f"/start {_short_dt(row.get('start_at'))}",
            f"демо {_short_dt(row.get('demo_at'))}",
            f"прослушал {_short_dt(row.get('listened_at'))}",
            f"предложение {_short_dt(row.get('offer_at'))}",
            f"клик оплаты {_short_dt(row.get('pay_click_at'))}",
            f"оплата {_short_dt(row.get('paid_at'))}",
        ])
        lines.extend([
            "",
            f"#{row.get('payment_id')} — {row.get('client')} — {row.get('amount')} — {row.get('status')}",
            f"Историческая метка (не проверенная атрибуция): {attr.get('source')} / {attr.get('campaign')} / {attr.get('creative')}",
            f"Заявленный расход (не подтверждён): {attr.get('ad_spend')}",
            format_verified_payment_entry(row.get("verified_entry")),
            f"От /start до оплаты: {row.get('time_to_payment')}",
            f"Путь: {path}",
        ])
    lines.extend(["", "Нажмите на оплату ниже, чтобы открыть карточку клиента: креатив, расход, сумма, прослушивания, подарки, рекомендации и повторная покупка."])
    return "\n".join(lines)
