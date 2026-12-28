from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any

from services.db import db
from services.chart_renderer import Chart, Series, Tick, DEFAULT_BLUE, automatic_axis, render_chart

log = logging.getLogger(__name__)

def _parse_plan_code_from_payload(payload: str | None) -> str | None:
    """payload формата sub:<plan_code>:<days> (или совместимые варианты)."""
    if not payload:
        return None
    payload = str(payload)
    if not payload.startswith("sub:"):
        return None
    parts = payload.split(":")
    if len(parts) >= 2:
        code = parts[1].strip()
        return code or None
    return None


def _to_day(ts: str | None) -> str | None:
    if not ts:
        return None
    # ожидаем ISO 8601 или "YYYY-MM-DD ..."
    s = str(ts)
    return s[:10] if len(s) >= 10 else None


def _day_to_dt(day: str) -> datetime:
    """Parse a calendar day for a real time axis."""
    return datetime.strptime(day, "%Y-%m-%d")


def _row_value(row: Any, key: str, index: int, default: Any = None) -> Any:
    try:
        if hasattr(row, "keys"):
            return row[key]
        return row[index]
    except (KeyError, IndexError, TypeError):
        return default
    except OSError:
        return default


def _safe_int(value: Any, default: int | None = None) -> int | None:
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _payment_columns(conn: Any) -> list[str]:
    try:
        return [row[1] for row in conn.execute("PRAGMA table_info(payments)").fetchall()]
    except (sqlite3.Error, TypeError, IndexError):
        return []
    except OSError:
        return []


def build_tariff_dynamics_images(plans: list[dict]) -> list[tuple[str, bytes]]:
    """Строит графики по каждому тарифу: цена (левая ось) + количество оплат (правая ось).

    Возвращает список (caption, png_bytes).
    """
    plan_map: dict[str, dict] = {}
    for raw_plan in plans or []:
        if not isinstance(raw_plan, dict):
            continue
        code = str(raw_plan.get("code") or "").strip()
        if code:
            plan_map[code] = raw_plan

    # 1) платежи
    payments_by_day: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    with db() as conn:
        # payload + paid_at или created_at
        # База у пользователей может быть старой версии без paid_at — делаем безопасно.
        columns = _payment_columns(conn)
        try:
            if "paid_at" in columns:
                rows = conn.execute(
                    "SELECT payload, created_at, paid_at FROM payments WHERE user_id IS NOT NULL ORDER BY id DESC LIMIT 50000"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload, created_at FROM payments WHERE user_id IS NOT NULL ORDER BY id DESC LIMIT 50000"
                ).fetchall()
        except (sqlite3.Error, OSError):
            log.exception("Не удалось прочитать платежи для динамики тарифов")
            rows = []

        for row in rows or []:
            payload = _row_value(row, "payload", 0)
            created_at = _row_value(row, "created_at", 1)
            paid_at = _row_value(row, "paid_at", 2)
            code = _parse_plan_code_from_payload(payload)
            if not code:
                continue
            day = _to_day(paid_at) or _to_day(created_at)
            if not day:
                continue
            payments_by_day[code][day] += 1

    # 2) история цен
    price_hist: dict[str, list[tuple[str, int | None, int]]] = defaultdict(list)
    with db() as conn:
        try:
            rows = conn.execute(
                "SELECT plan_code, old_price, new_price, changed_at_utc "
                "FROM plan_price_history ORDER BY changed_at_utc ASC"
            ).fetchall()
        except (sqlite3.Error, OSError):
            rows = []
        for row in rows or []:
            code = str(_row_value(row, "plan_code", 0, "") or "").strip()
            old_price = _safe_int(_row_value(row, "old_price", 1))
            new_price = _safe_int(_row_value(row, "new_price", 2))
            day = _to_day(_row_value(row, "changed_at_utc", 3))
            if not code or not day or new_price is None:
                continue
            price_hist[code].append((day, old_price, new_price))

    out: list[tuple[str, bytes]] = []

    # планы могут быть не только активные — берём те, что встречаются в оплатах/истории,
    # плюс активные из plan_map
    codes: set[str] = set(plan_map.keys()) | set(payments_by_day.keys()) | set(price_hist.keys())

    for code in sorted(codes):
        plan = plan_map.get(code, {})
        title = str(plan.get("title") or code)
        current_price = _safe_int(plan.get("price"))

        # собрать календарь дней
        days: set[str] = set(payments_by_day.get(code, {}).keys())
        for day, _old, _new in price_hist.get(code, []):
            days.add(day)
        if not days:
            # совсем нет данных — пропускаем
            continue

        all_days = sorted(days)

        # сформировать ряд цен как step (последнее значение)
        price_by_day: dict[str, int] = {}
        last_price: int | None = current_price

        # если есть история, пытаемся начать с old_price первой записи
        hist = price_hist.get(code, [])
        if hist:
            _first_day, first_old, _first_new = hist[0]
            if first_old is not None:
                last_price = first_old

        # применяем изменения по дням
        changes_by_day = {day: new for day, _old, new in hist}

        for day in all_days:
            if day in changes_by_day:
                last_price = changes_by_day[day]
            if last_price is None:
                # fallback: если цена повреждена или отсутствует, график остаётся доступным
                last_price = 0
            price_by_day[day] = last_price

        pay_by_day = payments_by_day.get(code, {})
        pay_series = [int(pay_by_day.get(day, 0)) for day in all_days]
        price_series = [int(price_by_day.get(day, 0)) for day in all_days]

        # Calendar offsets retain irregular gaps instead of collapsing
        # days with no payments. Same DB aggregation and both independent axes.
        dates = [_day_to_dt(day) for day in all_days]
        day_zero = dates[0]
        x = [float((day-day_zero).days) for day in dates]
        margin = max(0.5, x[-1]*0.05)
        # Limit the *labels*, not history. Preserve first and last date.
        step = max(1, (len(x)+9)//10)
        label_indices = sorted(set(range(0, len(x), step)) | {len(x)-1})
        ticks = tuple(Tick(x[i], dates[i].strftime("%d.%m.%y")) for i in label_indices)
        prices = [float(value) for value in price_series]
        payments = [float(value) for value in pay_series]
        chart = Chart(
            1400, 560, f"{title} ({code})", "Дата", -margin, x[-1]+margin, ticks,
            automatic_axis("Цена, ₽", prices),
            automatic_axis("Оплаты, шт", payments, include_zero=True, integers=True),
            (
                Series("", DEFAULT_BLUE, "line", tuple(zip(x, prices, strict=True))),
                Series("", DEFAULT_BLUE, "bar", tuple(zip(x, payments, strict=True)),
                       secondary=True, bar_width=0.8),
            ),
        )
        out.append((f"{title} — цена и оплаты", render_chart(chart)))

    return out

# Owner inspection over the canonical payment ledger and immutable invoice
# terms. No provider requests, price mutations, or second accounting ledger.
def _require_package_sales(staff_id: int) -> bool:
    from core.callbacks import ADMIN_TARIFFS
    from services.admin import is_superadmin, staff_roles
    from services.admin_permissions import admin_callback_allowed, get_allowed_perms

    owner = is_superadmin(staff_id)
    if not admin_callback_allowed(
        callback_data=ADMIN_TARIFFS,
        roles=staff_roles(staff_id),
        is_superadmin=owner,
        allowed_perms=None if owner else get_allowed_perms(staff_id),
    ):
        raise PermissionError("Нет доступа к отчёту по тарифам.")
    return owner


def _package_payment_terms(row: Any) -> tuple[str, str, int] | None:
    """Return only exact proven package/denomination/price, never today's price."""
    from services.payments.telegram_stars import parse_stars_payload
    from services.practice_token_contract import package_by_id

    amount = _safe_int(row["amount"])
    if amount is None or amount <= 0:
        return None
    if row["currency"] == "XTR":
        try:
            order = parse_stars_payload(row["payload"])
        except ValueError:
            return None
        if (row["telegram_charge_id"] and not row["telegram_charge_id"].startswith("yookassa:")
                and order.buyer_user_id == row["user_id"] and order.amount_xtr == amount):
            return order.package_id, "XTR", amount
        return None
    # YooKassa stores a payment with a deterministic charge key. A mere
    # provider_charge_id (shared field with Stars) is not sufficient proof.
    if (row["currency"] != "RUB" or not row["provider_charge_id"]
            or row["telegram_charge_id"] != "yookassa:" + row["provider_charge_id"]
            or row["payload"] != "yookassa:tokens"
            or row["quote_user_id"] != row["user_id"]
            or row["quote_amount_minor"] != amount or row["quote_currency"] != "RUB"):
        return None
    try:
        package = package_by_id(row["quote_package_id"])
    except ValueError:
        return None
    return (package.package_id, "RUB", amount) if package.public else None


def _package_sales_rows(*, days: int) -> list[Any]:
    from datetime import timedelta, timezone
    from services.db import get_db_ro
    from services.probe_ledger import SYNTHETIC_USER_ID_MAX, SYNTHETIC_USER_ID_MIN

    now = datetime.now(timezone.utc).replace(microsecond=0)
    start = now - timedelta(days=days)
    with get_db_ro() as conn:
        return conn.execute(
            """
            SELECT p.user_id,p.telegram_charge_id,p.provider_charge_id,p.payload,p.amount,p.currency,
                   p.provider_status,p.processing_status,p.side_effects_done_at_utc,p.problem,p.processing_error,
                   q.user_id AS quote_user_id,q.package_id AS quote_package_id,
                   q.amount_minor AS quote_amount_minor,q.currency AS quote_currency
            FROM payments p
            LEFT JOIN yookassa_checkout_quotes q ON p.provider_charge_id=q.provider_payment_id
            WHERE (p.payload='yookassa:tokens' OR p.currency='XTR' OR q.intent_id IS NOT NULL)
              AND p.user_id NOT BETWEEN ? AND ?
              AND p.created_at>=? AND p.created_at<=?
            ORDER BY p.id LIMIT 5001
            """,
            (SYNTHETIC_USER_ID_MIN, SYNTHETIC_USER_ID_MAX, start.isoformat(), now.isoformat()),
        ).fetchall()


def build_public_package_sales_report(package_id: str, *, days: int, staff_id: int) -> str:
    """Read-only aggregate inspection of fulfilled purchases at charged prices.

    The ledger's first observation time selects the cohort. Pending/refunded
    rows are not counted as current sales. Historical unbound invoices cannot
    be classified by public package; report them as unknown, never guess.
    """
    from services.practice_package_prices import current_price
    from services.practice_token_contract import package_by_id

    owner = _require_package_sales(staff_id)
    package = package_by_id(package_id)
    if not package.public or type(days) is not int or days not in (7, 30, 90):
        raise ValueError("Некорректный пакет или период.")
    rows = _package_sales_rows(days=days)
    if len(rows) > 5000:
        raise ValueError("Слишком много платежей. Выберите более короткий период.")
    actual: dict[tuple[str, int], int] = defaultdict(int)
    # Counts of excluded rows are not revenues or attributed conversions.
    unknown = waiting = refunded = 0
    for row in rows:
        terms = _package_payment_terms(row)
        if terms is None:
            unknown += 1
            continue
        pid, currency, amount = terms
        if pid != package.package_id:
            continue
        provider = str(row["provider_status"] or "").lower()
        processing = str(row["processing_status"] or "").lower()
        if provider == "refunded" or processing.startswith("refund"):
            refunded += 1
        elif (provider == "succeeded" and processing == "side_effects_done"
              and row["side_effects_done_at_utc"] and not row["problem"] and not row["processing_error"]):
            actual[currency, amount] += 1
        else:
            waiting += 1
    price = current_price(package.package_id)
    if _require_package_sales(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    lines = [
        f"📊 Продажи пакета · {package.title}",
        f"Последние {days} дней по дате первой записи платежа (UTC).",
        f"Текущая цена: {price.rub} ₽ / {price.xtr} Stars.",
        "Оплаты по фактически выставленным ценам, не по текущему тарифу.",
    ]
    for currency, current in (("RUB", price.rub * 100), ("XTR", price.xtr)):
        def units(value: int) -> str:
            return f"{value // 100}.{value % 100:02d} ₽" if currency == "RUB" else f"{value} Stars"

        values = sorted(((amount, count) for (cur, amount), count in actual.items() if cur == currency),
                        key=lambda item: (-item[1], item[0]))
        total = sum(count for _, count in values)
        gross = sum(amount * count for amount, count in values)
        lines.append(f"\n{currency}: {total} выполненных покупок · {units(gross)} валовая сумма; по текущей цене {actual.get((currency, current), 0)}.")
        if not values:
            lines.append("Нет подтверждённых выполненных покупок.")
        for amount, count in values[:8]:
            lines.append(f"• {units(amount)} × {count}")
        if len(values) > 8:
            lines.append(f"… ещё {len(values)-8} цен (включены в итог).")
    lines.extend((
        f"\nИсключены по этому пакету: не подтверждены/не выполнены {waiting}; возврат или сверка возврата {refunded}.",
        f"Без точной привязки к пакету во всём выбранном периоде: {unknown} (включая старые записи).",
        "Подарки входят как выполненная выдача подарка, не число слушателей. "
        "Суммы не являются прибылью или оценкой эффекта изменения цены; RUB и XTR не складываются.",
    ))
    return "\n".join(lines)
