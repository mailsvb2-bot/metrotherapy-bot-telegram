from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import tempfile
import threading
import weakref
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from typing import Any, Callable

from config.settings import settings
from core.paths import DATA_DIR
from services.charts import plot_mood, plot_overall, plot_state_ratings
from services.chart_renderer import Axis, Chart, ChartRenderError, Tick, DEFAULT_BLUE, ORANGE, indexed_series, render_chart, validate_png, x_bounds
from services.db.read_only import get_db_ro
from services.mood import series as mood_series
from services.state_ratings import series as state_series

log = logging.getLogger(__name__)

_progress_lock_guard = threading.Lock()
_progress_locks: weakref.WeakValueDictionary[tuple[Path, int, str], Any] = weakref.WeakValueDictionary()



@dataclass(frozen=True)
class MessengerProgressChart:
    title: str
    filename: str
    data: bytes


def build_progress_charts(user_id: int) -> list[MessengerProgressChart]:
    """Build the same progress-analysis chart set used by Telegram.

    This is intentionally messenger-neutral: Telegram may send the returned bytes
    as photos, VK may upload them as documents, and MAX can later get its own
    native media sender without duplicating analytics logic.
    """
    uid = int(user_id)
    charts: list[MessengerProgressChart] = []

    rows_state = state_series(uid, limit=400)
    rows_work = mood_series(uid, kind="work")
    rows_home = mood_series(uid, kind="home")

    if rows_state:
        charts.append(
            MessengerProgressChart(
                title="📈 Состояние",
                filename="metrotherapy_state.png",
                data=plot_state_ratings("Состояние", rows_state),
            )
        )

    if rows_work:
        charts.append(
            MessengerProgressChart(
                title="📈 Дорога на работу",
                filename="metrotherapy_work.png",
                data=plot_mood("Дорога на работу", rows_work),
            )
        )

    if rows_home:
        charts.append(
            MessengerProgressChart(
                title="📈 Дорога домой",
                filename="metrotherapy_home.png",
                data=plot_mood("Дорога домой", rows_home),
            )
        )

    if rows_work and rows_home:
        charts.append(
            MessengerProgressChart(
                title="📈 Общая динамика",
                filename="metrotherapy_overall.png",
                data=plot_overall(rows_work, rows_home),
            )
        )

    return charts


def with_chart_tempfile(chart: MessengerProgressChart, callback: Callable[[Path], object]) -> object:
    """Expose closed temporary PNG path for sender APIs, including Windows.

    ``NamedTemporaryFile(delete=True)`` keeps the handle open and prevents many
    Windows clients from reopening the path. A private temporary directory lets
    the callback open the file normally while still guaranteeing cleanup after it
    returns or raises.
    """

    with chart_tempfile_path() as path:
        path.write_bytes(bytes(chart.data))
        return callback(path)


@contextmanager
def chart_tempfile_path():
    """Private, send-lifetime path for APIs that require a reopenable file."""
    with tempfile.TemporaryDirectory(prefix="metrotherapy_chart_") as tmp_dir:
        yield Path(tmp_dir) / "chart.png"


def _optional_score(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        score = float(value)
    except TypeError:
        return None
    except ValueError:
        return None
    if not math.isfinite(score) or score < -10 or score > 10:
        return None
    return score


def _chart_cache_dir() -> Path:
    return (Path(DATA_DIR) / "cache" / "metrotherapy_vk_charts").resolve()


def _latest_session_id(records: list[dict[str, Any]]) -> int:
    session_ids: list[int] = []
    for row in records:
        try:
            session_id = int(row.get("id") or 0)
        except TypeError:
            continue
        except ValueError:
            continue
        if session_id > 0:
            session_ids.append(session_id)
    return max(session_ids, default=len(records))


def _atomic_save_png(png: bytes, out_path: Path) -> bool:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    stage_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{out_path.stem}.",
            suffix=".tmp",
            dir=str(out_path.parent),
            delete=False,
        ) as tmp:
            stage_path = Path(tmp.name)
        stage_path.write_bytes(png)
        if not stage_path.is_file() or stage_path.stat().st_size <= 0:
            raise OSError("chart_stage_empty")
        os.replace(stage_path, out_path)
        stage_path = None
        try:
            out_path.chmod(0o600)
        except OSError:
            log.warning("Progress chart permission hardening failed: path=%s", out_path, exc_info=True)
        return True
    except OSError:
        log.exception("Progress chart atomic save failed: path=%s", out_path)
        return False
    finally:
        if stage_path is not None:
            try:
                stage_path.unlink(missing_ok=True)
            except OSError:
                log.warning("Progress chart stage cleanup failed: path=%s", stage_path, exc_info=True)


def _progress_period(period: str | None) -> str:
    normalized = str(period or "all").strip().casefold()
    return normalized if normalized in {"today", "yesterday"} else "all"


def _chart_cache_fingerprint(records: list[dict[str, Any]]) -> str:
    # Cache must change when pre/post values change inside the same session.
    data = [
        [
            row.get("id"), row.get("day"), row.get("anchor_id"),
            _optional_score(row.get("pre_score")),
            _optional_score(row.get("post_score")),
        ]
        for row in records
    ]
    encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def _progress_lock(user_id: int, period: str):
    key = (_chart_cache_dir(), int(user_id), _progress_period(period))
    with _progress_lock_guard:
        lock = _progress_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _progress_locks[key] = lock
        return lock


def build_vk_mood_progress_chart_path(user_id: int, *, period: str = "all") -> Path | None:
    """Return the cache path for inspection; delivery uses the byte snapshot."""
    with _progress_lock(user_id, period):
        result = _build_vk_mood_progress_chart(user_id, period=period)
        return result[0] if result is not None else None


def build_vk_mood_progress_chart_snapshot(user_id: int, *, period: str = "all") -> MessengerProgressChart | None:
    """Share rendering per canonical account/period, never share a mutable upload path."""
    with _progress_lock(user_id, period):
        result = _build_vk_mood_progress_chart(user_id, period=period)
        if result is None:
            return None
        return MessengerProgressChart("📈 Ваш график изменения состояния", "metrotherapy_state_change.png", result[1])


def _build_vk_mood_progress_chart(user_id: int, *, period: str) -> tuple[Path, bytes] | None:
    """One cache/render owner returns both the path and the exact immutable bytes."""
    period = _progress_period(period)
    first_day, end_day = "", ""
    if period != "all":
        try:
            today = datetime.now(ZoneInfo(str(settings.TIMEZONE or "Europe/Moscow"))).date()
        except (ValueError, KeyError):
            today = datetime.now(ZoneInfo("Europe/Moscow")).date()
        target_day = today if period == "today" else today - timedelta(days=1)
        # Filter before the bounded history window, using the user/day index.
        # A busy day must not hide yesterday's actual ratings.
        first_day, end_day = target_day.isoformat(), (target_day + timedelta(days=1)).isoformat()

    with get_db_ro() as conn:
        rows = conn.execute(
            """
            SELECT id, day, slot, kind, anchor_id, pre_score, post_score, audio_sent
            FROM mood_sessions
            WHERE user_id=?
              AND (pre_score IS NOT NULL OR post_score IS NOT NULL)
              AND (? = 1 OR (day >= ? AND day < ?))
            ORDER BY id DESC
            LIMIT 80
            """,
            (int(user_id), int(period == "all"), first_day, end_day),
        ).fetchall()

    # Bound the selected period, then restore chronological order.
    records = [dict(row) for row in reversed(rows)]
    if not records:
        return None

    labels: list[str] = []
    pre_values: list[float | None] = []
    post_values: list[float | None] = []
    delta_values: list[float | None] = []

    for index, row in enumerate(records, start=1):
        anchor = row.get("anchor_id")
        day = str(row.get("day") or "")
        label = f"№{anchor}" if anchor not in (None, "") else str(index)
        if day:
            label = f"{label}\n{day[-5:]}"
        labels.append(label)

        pre_score = _optional_score(row.get("pre_score"))
        post_score = _optional_score(row.get("post_score"))
        pre_values.append(pre_score)
        post_values.append(post_score)
        delta_values.append(
            (post_score - pre_score)
            if pre_score is not None and post_score is not None
            else None
        )

    if not any(value is not None for value in pre_values + post_values):
        log.warning("VK progress chart skipped: no valid finite scores user_id=%s", user_id)
        return None

    uid = int(user_id)
    latest_session_id = _latest_session_id(records)
    out_dir = _chart_cache_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"progress_{uid}_{period}_{latest_session_id}_{len(records)}_native1_{_chart_cache_fingerprint(records)}.png"
    if out_path.is_file():
        try:
            if out_path.stat().st_size > 16 * 1024 * 1024:
                raise ChartRenderError("chart_invalid_png")
            png = out_path.read_bytes()
            validate_png(png, 1400, 770)
        except (ChartRenderError, OSError):
            log.warning("VK progress chart invalid cache; regenerating user_id=%s", uid)
        else:
            log.info("VK progress chart cache hit: user_id=%s path=%s", user_id, out_path)
            return out_path, png

    lo, hi = x_bounds(len(labels), start=1, bars=True)
    series = []
    if any(value is not None for value in pre_values):
        series.append(indexed_series("До", DEFAULT_BLUE, pre_values, start=1))
    if any(value is not None for value in post_values):
        series.append(indexed_series("После", ORANGE, post_values, start=1))
    if any(value is not None for value in delta_values):
        series.append(indexed_series(
            "Изменение", DEFAULT_BLUE, delta_values, start=1, kind="bar", bar_width=0.8,
        ))
    try:
        # Keep the canonical -10..+10 receive scale and all points. The
        # renderer thins crowded labels but never drops observations.
        chart = Chart(
            1400, 770, "Метротерапия — динамика состояния", "Практики",
            lo, hi, tuple(Tick(float(i), name) for i, name in enumerate(labels, 1)),
            Axis("Оценка состояния от -10 до +10", -10.5, 10.5,
                 tuple(i*2.5 for i in range(-4, 5))), None, tuple(series), zero_line=True,
        )
        png = render_chart(chart)
        if not _atomic_save_png(png, out_path):
            raise ChartRenderError("chart_cache_write_failed")
    except (ChartRenderError, ValueError, OSError) as exc:
        log.exception("VK progress chart rendering failed: user_id=%s", user_id)
        raise ChartRenderError("chart_progress_render_failed") from exc

    legacy_path = out_dir / f"progress_{uid}.png"
    stale_paths = [legacy_path, *out_dir.glob(f"progress_{uid}_{period}_*.png")]
    for stale_path in stale_paths:
        if stale_path == out_path:
            continue
        try:
            if stale_path.exists() and stale_path.is_file():
                stale_path.unlink()
        except OSError:
            log.warning(
                "VK progress chart stale cache cleanup failed: path=%s",
                stale_path,
                exc_info=True,
            )

    log.info("VK progress chart built: user_id=%s path=%s", user_id, out_path)
    return out_path, png
