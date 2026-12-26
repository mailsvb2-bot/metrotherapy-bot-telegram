from __future__ import annotations

from typing import Any

from services.growth_conversion_event_bridge import event_conversion_bridge_snapshot
from services.growth_conversion_hub import build_conversion_hub_report


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def format_event_bridge_status(snapshot: dict[str, Any]) -> str:
    if not bool(snapshot.get("ok")):
        return "\n".join([
            "🔄 Event bridge",
            "— status: DEGRADED",
            f"— error: {snapshot.get('error') or 'unknown'}",
            "— основной runtime не блокируется",
        ])
    pending = bool(snapshot.get("pending_events"))
    return "\n".join([
        "🔄 Event bridge",
        "— status: PENDING · события ожидают обработки" if pending else "— status: OK",
        f"— cursor event_id: {_safe_int(snapshot.get('last_event_id'))}",
        f"— last batch: {_safe_int(snapshot.get('last_batch_size'))}",
        f"— inserted: {_safe_int(snapshot.get('last_inserted'))}",
        f"— duplicates: {_safe_int(snapshot.get('last_duplicates'))}",
        f"— updated_at: {snapshot.get('updated_at') or '—'}",
    ])


def build_growth_conversion_runtime_report(period: str = "today") -> str:
    base = build_conversion_hub_report(period)
    bridge = format_event_bridge_status(event_conversion_bridge_snapshot())
    return base + "\n\n" + bridge + "\n\n" + (
        "📥 Локальная сверка — CSV по кампаниям и мессенджерам; "
        "только подтверждённые переходы старше 24 часов без отзыва согласия. "
        "Оплата означает валовой оплаченный переход, не чистую выручку. "
        "Период — дата выбора канала (UTC). Способы оплаты могут пересекаться.\n"
        "Посетитель может отключить локальный учёт в боте командой /measurementoff; прежние переходы исключаются из рекомендаций.\n"
        "Яндекс Директ / VK Реклама: передача заблокирована. "
        "Нет отдельного согласия на передачу, подтверждённого идентификатора рекламного клика "
        "и проверенного контракта отправки. Локальная выгрузка не является импортом в кабинет."
    )


def build_local_conversion_export(period: str, *, staff_id: int, horizon_hours: int | None = None) -> bytes:
    """Download only mature, non-withdrawn first-party aggregate counts.

    This is not a provider import format. The existing cohort read model is
    the sole source and the same fresh report authorization applies.
    """
    import csv
    import io

    from services.growth_autopilot import (
        _require_provider_report,
        _verified_acquisition_snapshot,
        normalize_period,
    )

    owner = _require_provider_report(staff_id)
    if period != normalize_period(period):
        raise ValueError("Некорректный период отчёта.")
    summary = (_verified_acquisition_snapshot(period, horizon_hours=horizon_hours)
               if horizon_hours is not None else _verified_acquisition_snapshot(period))
    if not summary["complete"]:
        if summary.get("bridge_pending_choices"):
            raise ValueError("Ещё не обработаны события согласованных переходов. Повторите выгрузку после фоновой сверки.")
        raise ValueError("Доказательства неполны. Выгрузка недоступна.")
    # Recheck on completion; stale buttons or revoked permissions do not
    # authorize a download.
    if _require_provider_report(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    eligible = [row for row in summary["items"] if row["mature_choices"]]
    if not eligible:
        raise ValueError(f"Нет подтверждённых переходов старше {horizon_hours or 24} ч без отзыва согласия.")

    def cell(value: Any) -> str:
        # Legacy imports could carry spreadsheet-formula characters even though
        # the live ad-link owner sanitizes its labels.
        value = str(value).strip()
        return "'" + value if value.startswith(("=", "+", "-", "@")) else value

    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    window_header = ["first_hours_from_choice"] if horizon_hours is not None else []
    writer.writerow(["scope", "period_choice_utc", *window_header, "source", "campaign", "creative", "messenger",
                     "choices", "starts", "demo_ack", "tariff_open", "gross_paid_visits",
                     "gross_yookassa_visits_rub", "gross_stars_visits_xtr", "provider_import_allowed"])
    fields = ("choices", "starts", "demo_ack", "tariff_open", "paid", "paid_yookassa", "paid_stars")
    for row in eligible:
        writer.writerow(["local_first_party_only", period, *([horizon_hours] if horizon_hours is not None else []),
                         *[cell(row[key]) for key in ("source", "campaign", "creative", "platform")],
                         *[row["mature_" + key] for key in fields], "false"])
    return stream.getvalue().encode("utf-8-sig")


def build_local_creative_review(period: str, *, staff_id: int, page: int = 0, horizon_hours: int | None = None) -> tuple[str, bool]:
    """Read the same verified cohort owner as local CSV, never a provider report."""
    from services.growth_autopilot import _require_provider_report, _verified_acquisition_snapshot, normalize_period
    from services.growth_creative_diagnostics import format_local_creative_review

    owner = _require_provider_report(staff_id)
    if period != normalize_period(period):
        raise ValueError("Некорректный период отчёта.")
    summary = (_verified_acquisition_snapshot(period, horizon_hours=horizon_hours)
               if horizon_hours is not None else _verified_acquisition_snapshot(period))
    result = format_local_creative_review(summary, period=period, page=page)
    if _require_provider_report(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    return result
