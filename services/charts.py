from __future__ import annotations
import logging


"""Графики прогресса (PNG) для Telegram.

Требования:
- Отправлять как изображение (photo) прямо в чат.
- 3 графика: работа, дом, общая динамика.
- Разные цвета линий, общий нативный PNG-рендер.
- Без сброса данных: строим по всей истории.
"""

import time
import os
from collections import OrderedDict
from threading import RLock
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from config.settings import settings
from typing import Any

from services.chart_renderer import (
    Axis, Chart, Series, Tick, RED, BLUE, DEFAULT_BLUE, ORANGE, automatic_axis,
    chart_cache_key, finite_number, indexed_series, render_chart, x_bounds,
)

# Bounded PNG cache: fast repeated clicks without unbounded process memory growth.
_CHART_CACHE: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
_CHART_CACHE_TTL = 10 * 60
_CHART_CACHE_LOCK = RLock()


def _cache_limit(name: str, default: int, *, minimum: int = 0) -> int:
    raw = (os.getenv(name) or str(default)).strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logging.getLogger(__name__).warning("Invalid %s=%r; using %s", name, raw, default)
        return default
    return max(minimum, value)


def _prune_chart_cache(now: float) -> None:
    for stale_key, (created_at, _data) in list(_CHART_CACHE.items()):
        if now - created_at >= _CHART_CACHE_TTL:
            _CHART_CACHE.pop(stale_key, None)


def _chart_cache_get(key: str) -> bytes | None:
    now = time.time()
    with _CHART_CACHE_LOCK:
        _prune_chart_cache(now)
        item = _CHART_CACHE.get(key)
        if item is None:
            return None
        _CHART_CACHE.move_to_end(key)
        return item[1]


def _chart_cache_put(key: str, data: bytes) -> None:
    max_entries = _cache_limit("CHART_CACHE_MAX_ENTRIES", 64)
    max_bytes = _cache_limit("CHART_CACHE_MAX_BYTES", 32 * 1024 * 1024)
    payload = bytes(data)
    if max_entries <= 0 or max_bytes <= 0 or len(payload) > max_bytes:
        return
    now = time.time()
    with _CHART_CACHE_LOCK:
        _prune_chart_cache(now)
        _CHART_CACHE.pop(key, None)
        _CHART_CACHE[key] = (now, payload)
        total_bytes = sum(len(item[1]) for item in _CHART_CACHE.values())
        while _CHART_CACHE and (len(_CHART_CACHE) > max_entries or total_bytes > max_bytes):
            _old_key, (_created_at, old_payload) = _CHART_CACHE.popitem(last=False)
            total_bytes -= len(old_payload)


def _cached_render(chart: Chart) -> bytes:
    key = chart_cache_key(chart)
    cached = _chart_cache_get(key)
    if cached is not None:
        return cached
    out = render_chart(chart)
    _chart_cache_put(key, out)
    return out


def _rget(r: Any, key: str, default: Any = None) -> Any:
    """Безопасно достаёт значение из dict / sqlite3.Row / любых mapping-подобных."""
    try:
        return r.get(key, default) # type: ignore[attr-defined]
    except AttributeError:
        try:
            return r[key] # type: ignore[index]
        except (TypeError, KeyError, IndexError):
            return default

def _to_points(rows: list[dict[str, Any]], key: str) -> list[float | None]:
    out: list[float | None] = []
    for r in rows:
        v = _rget(r, key)
        out.append(finite_number(v))
    return out


def _x_labels(rows: list[dict[str, Any]], max_labels: int = 8) -> tuple[list[int], list[str]]:
    """Позиции и подписи оси X.

    Требование UX: время на графике должно соответствовать реальному локальному времени,
    которое выбрал пользователь (TIMEZONE). Используем created_at_utc -> local HH:MM.
    Устойчиво работает даже при пустых данных.
    """
    n = len(rows)
    if n == 0:
        return ([0], [""])

    def _fmt_time(r: dict[str, Any]) -> str:
        created = str(_rget(r, "created") or "").strip()
        if not created:
            return str(_rget(r, "day") or "")[5:]
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            dt = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(
                ZoneInfo(getattr(settings, "TIMEZONE", "Europe/Moscow")))
            # Keep the requested local time, plus its date so identical
            # clock times across different practices remain distinguishable.
            return dt.strftime("%d.%m.%y\n%H:%M")
        except (ValueError, TypeError, KeyError):
            return str(_rget(r, "day") or "")[5:]

    if n == 1:
        return ([0], [_fmt_time(rows[0])])

    step = max(1, n // max_labels)
    tick_pos = list(range(0, n, step))
    tick_lbl = [_fmt_time(rows[i]) for i in tick_pos]
    return tick_pos, tick_lbl


def _ticks(rows: list[dict[str, Any]]) -> tuple[Tick, ...]:
    positions, labels = _x_labels(rows)
    return tuple(Tick(float(position), label) for position, label in zip(positions, labels, strict=True))


def _mood_axis() -> Axis:
    return Axis("самооценка", -10.5, 10.5, tuple(i*2.5 for i in range(-4, 5)))


def plot_mood(kind_title: str, rows: list[dict[str, Any]]) -> bytes:
    """Graph for the actual work/home/user rating history, with red before and blue after."""
    lo, hi = x_bounds(len(rows))
    return _cached_render(Chart(
        1280, 672, kind_title, "", lo, hi, _ticks(rows), _mood_axis(), None,
        (indexed_series("что стало", BLUE, _to_points(rows, "post")),
         indexed_series("что было", RED, _to_points(rows, "pre"))),
    ))


def plot_overall(rows_work: list[dict[str, Any]], rows_home: list[dict[str, Any]]) -> bytes:
    """Aggregate the same chronologically ordered before/after averages."""
    rows = (rows_work or []) + (rows_home or [])
    try:
        rows.sort(key=lambda row: _rget(row, "created") or "")
    except (TypeError, KeyError) as exc:
        logging.getLogger(__name__).exception("Chart sorting error: %s", exc)
    avg: list[float | None] = []
    for row in rows:
        values = [value for value in (finite_number(_rget(row, "pre")), finite_number(_rget(row, "post"))) if value is not None]
        avg.append(sum(values)/len(values) if values else None)
    lo, hi = x_bounds(len(rows))
    return _cached_render(Chart(
        1280, 672, "Общая динамика состояния", "", lo, hi, _ticks(rows), _mood_axis(), None,
        (indexed_series("среднее", DEFAULT_BLUE, avg),),
    ))


def plot_state_ratings(title: str, rows: list[dict[str, Any]]) -> bytes:
    """Standalone state ratings, 1..10; missing ratings remain gaps."""
    lo, hi = x_bounds(len(rows))
    return _cached_render(Chart(
        1280, 672, title, "", lo, hi, _ticks(rows),
        Axis("оценка", 0.5, 10.5, tuple(float(i) for i in range(1, 11))), None,
        (indexed_series("оценка", DEFAULT_BLUE, _to_points(rows, "rating")),),
    ))


def _chart_day(row: dict[str, Any], key: str) -> datetime | None:
    try:
        date_value = datetime.fromisoformat(str(_rget(row, key) or "").replace("Z", "+00:00"))
        if date_value.tzinfo:
            date_value = date_value.astimezone(ZoneInfo(settings.TIMEZONE))
        return datetime.combine(date_value.date(), datetime.min.time())
    except (ValueError, TypeError, KeyError):
        return None


def plot_tariffs_dynamics(title: str, price_events: list[dict[str, Any]], payments_daily: list[dict[str, Any]]) -> bytes:
    """Compare price events and daily payments on the same calendar axis."""
    prices = _to_points(price_events, "new_price")
    counts = [finite_number(_rget(row, "cnt")) or 0.0 for row in payments_daily]
    price_dates = [_chart_day(row, "created") or _chart_day(row, "day") for row in price_events]
    payment_dates = [_chart_day(row, "day") for row in payments_daily]
    all_dates = price_dates + payment_dates
    if all_dates and all(day is not None for day in all_dates):
        calendar = sorted(set(day for day in all_dates if day is not None))
        origin = calendar[0]
        date_x = {day: float((day-origin).days) for day in calendar}
        def points(dates, values):
            return tuple(sorted(((date_x[day], value) for day, value in zip(dates, values, strict=True)), key=lambda pair: pair[0]))
        px, cx = points(price_dates, prices), points(payment_dates, counts)
        margin = max(0.5, date_x[calendar[-1]]*0.05)
        lo, hi = -margin, date_x[calendar[-1]]+margin
        step = max(1, (len(calendar)+7)//8)
        labels = sorted(set(range(0, len(calendar), step)) | {len(calendar)-1})
        ticks = tuple(Tick(date_x[calendar[i]], calendar[i].strftime("%d.%m.%y")) for i in labels)
        label = "Дата"
    else:
        # Keep the old value visibility for damaged/missing dates, but do
        # not misrepresent independent sequences as aligned observations.
        px, cx = tuple(enumerate(prices)), tuple(enumerate(counts))
        lo, hi = x_bounds(max(len(prices), len(counts)))
        ticks = ()
        label = "Порядок записей (не календарь)" if all_dates else ""
    series = []
    if prices:
        series.append(Series("новая цена (события)", DEFAULT_BLUE, "line", px))
    if counts:
        series.append(Series("оплат/день", ORANGE, "line", cx, secondary=True))
    return _cached_render(Chart(
        1312, 704, title, label, lo, hi, ticks, automatic_axis("цена, ₽", prices),
        automatic_axis("оплат/день", counts, integers=True), tuple(series),
    ))
