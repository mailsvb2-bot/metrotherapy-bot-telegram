from __future__ import annotations

from typing import Any

from services.growth_conversion_event_bridge import event_conversion_bridge_snapshot
from services.growth_conversion_hub import build_conversion_hub_report, format_external_conversion_readiness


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
    readiness_audit = format_external_conversion_readiness(period)
    bridge = format_event_bridge_status(event_conversion_bridge_snapshot())
    from services.growth_yandex_metrika import metrika_configuration

    config = metrika_configuration()
    readiness = "настроено, OAuth не проверен" if config["enabled"] and config["token_present"] and config["counter_id"] else "чтение не настроено"
    bridge += f"\n— Яндекс Метрика: {readiness}; запись и отправка заблокированы."
    return base + "\n\n" + bridge + "\n\n" + readiness_audit + "\n\n" + (
        "📥 Локальная сверка — CSV по кампаниям и мессенджерам; "
        "только подтверждённые переходы старше 24 часов без отзыва согласия. "
        "Оплата означает валовой оплаченный переход, не чистую выручку. "
        "Период — дата выбора канала (UTC). Способы оплаты могут пересекаться.\n"
        "Прямые входы без сайта: отдельный анализ и CSV, первые 24/168 ч от подтверждённого старта; выбор сайта не требуется.\n"
        "Посетитель может отключить локальный учёт в боте командой /measurementoff; прежние переходы исключаются из рекомендаций.\n"
        "Яндекс Директ / VK Реклама: передача заблокирована. "
        "Нет отдельного согласия на передачу, подтверждённого идентификатора рекламного клика "
        "и проверенного контракта отправки. Локальная выгрузка не является импортом в кабинет."
    )


def build_owner_conversion_hub_report(period: str, *, staff_id: int) -> str:
    """Private native read through the existing report authority, no provider calls."""
    from services.growth_autopilot import _require_provider_report, normalize_period

    owner = _require_provider_report(staff_id)
    if period != normalize_period(period):
        raise ValueError("Некорректный период отчёта.")
    from sqlite3 import Error as DatabaseError
    from psycopg import Error as PsycopgError

    try:
        text = build_growth_conversion_runtime_report(period)
    except PermissionError:
        raise
    except (DatabaseError, PsycopgError, OSError):
        if _require_provider_report(staff_id) != owner:
            raise PermissionError("Права изменились во время проверки.") from None
        return "Данные конверсий недоступны. Внешняя отправка запрещена."
    # Configuration belongs to the existing owner-only connection report, not
    # to the marketing staff scope or to a conversion recipient/provider.
    if owner:
        from services.growth_provider_readiness import build_provider_readiness_snapshot, format_passive_conversion_configuration

        try:
            configuration = build_provider_readiness_snapshot(staff_id, probe="")
        except PermissionError:
            raise
        except (DatabaseError, PsycopgError, OSError):
            text += "\n\nПодключения для конверсий: локальная конфигурация недоступна. Внешняя отправка запрещена."
        except (ValueError, RuntimeError):
            text += "\n\nПодключения для конверсий: локальная конфигурация недоступна. Внешняя отправка запрещена."
        else:
            text += "\n\n" + format_passive_conversion_configuration(configuration)
    if _require_provider_report(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    return text


def _direct_mature_summary(period: str, horizon_hours: int) -> dict[str, Any]:
    from services.funnel_analytics import direct_entry_breakdown
    from services.growth_autopilot import _period_start, _utc_now

    if horizon_hours not in (24, 168):
        raise ValueError("Некорректное окно наблюдения.")
    as_of = _utc_now()
    start = _period_start(period, now=as_of)
    report = direct_entry_breakdown(start, now=as_of)
    window = report.get("maturity" if horizon_hours == 24 else "maturity_168h") or {"complete": False}
    return {**window, "period_start_utc": start, "observed_through_utc": as_of.isoformat()}


def _csv_cell(value: Any) -> str:
    # Imported labels cannot turn an aggregate CSV into a spreadsheet formula.
    value = str(value).strip()
    return "'" + value if value.startswith(("=", "+", "-", "@")) else value


def build_local_conversion_export(period: str, *, staff_id: int, horizon_hours: int | None = None,
                                  entry_kind: str = "chooser") -> bytes:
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
    if entry_kind not in {"chooser", "direct"}:
        raise ValueError("Некорректный вид входа.")
    if entry_kind == "direct":
        from services.growth_creative_diagnostics import direct_review_items

        window = _direct_mature_summary(period, 24 if horizon_hours is None else horizon_hours)
        items = direct_review_items(window)
        if _require_provider_report(staff_id) != owner:
            raise PermissionError("Права изменились во время проверки.")
        if items is None:
            raise ValueError("Доказательства неполны. Выгрузка недоступна.")
        if not items:
            raise ValueError("Нет зрелых подтверждённых прямых входов.")
        stream = io.StringIO(newline="")
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(["scope", "period", "period_start_utc", "observed_through_utc", "first_hours_from_start", "registered_link_id",
                         "ad_provider", "campaign", "creative", "messenger",
                         "starts", "demo_ack", "tariff_open", "gross_paid_starts",
                         "gross_yookassa_starts_rub", "gross_stars_starts_xtr", "provider_import_allowed"])
        fields = ("starts", "demo_ack", "tariff_open", "paid", "paid_yookassa", "paid_stars")
        for row in items:
            writer.writerow(["local_direct_first_party_only", period, window["period_start_utc"] or "", window["observed_through_utc"], window["horizon_hours"],
                             *[_csv_cell(row[key]) for key in ("registered_link_id", "ad_provider", "campaign", "creative", "platform")],
                             *[row["mature_"+field] for field in fields], "false"])
        return stream.getvalue().encode("utf-8-sig")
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

    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    window_header = ["first_hours_from_choice"] if horizon_hours is not None else []
    writer.writerow(["scope", "period", "period_choice_utc", "observed_through_utc", *window_header, "registered_link_id", "source", "campaign", "creative", "messenger",
                     "choices", "starts", "demo_ack", "tariff_open", "gross_paid_visits",
                     "gross_yookassa_visits_rub", "gross_stars_visits_xtr", "provider_import_allowed"])
    fields = ("choices", "starts", "demo_ack", "tariff_open", "paid", "paid_yookassa", "paid_stars")
    for row in eligible:
        writer.writerow(["local_first_party_only", period, summary["period_start_utc"] or "", summary["observed_through_utc"], *([horizon_hours] if horizon_hours is not None else []),
                         *[_csv_cell(row[key]) for key in ("registered_link_id", "source", "campaign", "creative", "platform")],
                         *[row["mature_" + key] for key in fields], "false"])
    return stream.getvalue().encode("utf-8-sig")


def build_local_creative_review(period: str, *, staff_id: int, page: int = 0, horizon_hours: int | None = None,
                                entry_kind: str = "chooser") -> tuple[str, bool]:
    """Read the same verified cohort owner as local CSV, never a provider report."""
    from services.growth_autopilot import _require_provider_report, _verified_acquisition_snapshot, normalize_period
    from services.growth_creative_diagnostics import format_local_creative_review

    owner = _require_provider_report(staff_id)
    if period != normalize_period(period):
        raise ValueError("Некорректный период отчёта.")
    if entry_kind not in {"chooser", "direct"}:
        raise ValueError("Некорректный вид входа.")
    if entry_kind == "direct":
        from services.growth_creative_diagnostics import format_direct_creative_review

        summary = _direct_mature_summary(period, 24 if horizon_hours is None else horizon_hours)
        result = format_direct_creative_review(summary, period=period, page=page)
        if _require_provider_report(staff_id) != owner:
            raise PermissionError("Права изменились во время проверки.")
        return result
    summary = (_verified_acquisition_snapshot(period, horizon_hours=horizon_hours)
               if horizon_hours is not None else _verified_acquisition_snapshot(period))
    result = format_local_creative_review(summary, period=period, page=page)
    if _require_provider_report(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    return result


def _build_native_creative_review(*, staff_id: int, parameters: tuple[str, int, int], entry_kind: str) -> str:
    """Same authorized first-party cohort review for private text commands."""
    import sqlite3

    period, horizon, page = parameters
    try:
        text, has_next = build_local_creative_review(period, staff_id=staff_id, page=page,
                                                    horizon_hours=horizon, entry_kind=entry_kind)
    except PermissionError:
        raise
    except sqlite3.Error:
        return "Данные недоступны, никаких изменений."
    except OSError:
        return "Данные недоступны, никаких изменений."
    except RuntimeError:
        return "Данные недоступны, никаких изменений."
    command = "direct-review" if entry_kind == "direct" else "creative-review"
    if page:
        text += f"\nНазад: /adfunding {command} {period} {horizon} {page-1}"
    if has_next:
        text += f"\nДалее: /adfunding {command} {period} {horizon} {page+1}"
    text += "\nCSV — в существующем Conversion Hub Telegram (" + ("Прямые входы без сайта" if entry_kind == "direct" else "Равное окно выбора") + ")."
    return text


def build_native_direct_review(*, staff_id: int, parameters: tuple[str, int, int]) -> str:
    return _build_native_creative_review(staff_id=staff_id, parameters=parameters, entry_kind="direct")


def build_native_creative_review(*, staff_id: int, parameters: tuple[str, int, int]) -> str:
    return _build_native_creative_review(staff_id=staff_id, parameters=parameters, entry_kind="chooser")


def build_metrika_admin_report(period: str = "today", *, staff_id: int) -> str:
    """Explicit, freshly authorized read of official counter/goal/report APIs."""
    from datetime import datetime, timedelta, timezone

    from services.growth_autopilot import _require_provider_report, normalize_period
    from services.growth_yandex_metrika import MetrikaBlocked, MetrikaUnavailable, YandexMetrika

    owner = _require_provider_report(staff_id)
    if period != normalize_period(period):
        raise ValueError("Некорректный период отчёта.")
    try:
        cabinet = YandexMetrika.from_env()

        def recheck() -> None:
            if _require_provider_report(staff_id) != owner or YandexMetrika.from_env() != cabinet:
                raise PermissionError("Права или счётчик изменились во время проверки.")

        recheck()
        evidence = cabinet.reconcile_goals()
        recheck()
        end = datetime.now(timezone.utc).date() - timedelta(days=1)
        days = {"today": 1, "week": 7, "month": 30, "all": 93}[period]
        begin = end - timedelta(days=days - 1)
        verified = [(name, item["id"]) for name, item in evidence["goals"].items() if item["status"] == "verified"]
        metrics = ["ym:s:visits", "ym:s:users", *(f"ym:s:goal{goal_id}reaches" for _, goal_id in verified)]
        report = cabinet.get_report({"date1": begin.isoformat(), "date2": end.isoformat(), "metrics": ",".join(metrics)})
        recheck()
    except (MetrikaBlocked, MetrikaUnavailable) as exc:
        if _require_provider_report(staff_id) != owner:
            raise PermissionError("Права изменились во время проверки.") from None
        return f"📊 Яндекс Метрика: данные недоступны ({exc}).\nВнешняя отправка и запись целей заблокированы."

    lines = [
        "📊 Яндекс Метрика — подтверждённое чтение API",
        f"Счётчик: {evidence['counter_id']}",
        f"Статус счётчика: {'активен' if evidence.get('counter_status') == 'active' else 'не подтверждён'}",
        f"Права владельца: {'подтверждены' if evidence.get('owner_permission_verified') else 'не подтверждены'}; уровень: {evidence.get('counter_permission', 'unknown')}",
        f"Завершённые дни: {begin.isoformat()} — {end.isoformat()} (до вчера UTC; даты в часовом поясе счётчика)",
        "Все периоды ограничены максимум 93 днями.",
        f"Выборка: {'возможна' if report['sampled'] else 'нет'}",
        f"Визиты: {report['totals'][0]}; посетители: {report['totals'][1]}",
        "Цели сайта (конфигурация, не доказательство срабатывания):",
        *[f"— {name}: {item['status']}" for name, item in evidence["goals"].items()],
        *[f"— {name}: достижений {count}" for (name, _), count in zip(verified, report["totals"][2:], strict=True)],
        "Запись целей и выгрузка конверсий: blocked. Ни одна индивидуальная конверсия не подтверждена.",
    ]
    return "\n".join(lines)


def authorize_studio_experiment(staff_id: int) -> bool:
    """The same exact local Studio report permissions for discovery/readback."""
    from services.admin import is_platform_admin
    from services.admin_ad_links import _require_link_actor
    from services.admin_creative_planning import require_workspace
    from services.growth_autopilot import _require_provider_report

    if not is_platform_admin(staff_id):
        raise PermissionError("Нет доступа к денежному отчёту эксперимента.")
    require_workspace(staff_id)
    _require_link_actor(staff_id)
    return _require_provider_report(staff_id)


def build_studio_experiment_catalog(*, staff_id: int, before: int = 0) -> tuple[str, int | None]:
    from services.admin_ad_links import read_studio_experiment_catalog

    owner = authorize_studio_experiment(staff_id)
    inventory, next_before, skipped = read_studio_experiment_catalog(before)
    if authorize_studio_experiment(staff_id) != owner:
        raise PermissionError("Права изменились во время проверки.")
    lines = ["📚 Локальные эксперименты · подтверждённые регистрации",
             "Здесь доступны ранее созданные ссылки Studio, даже если исходная команда потеряна."]
    for item in inventory:
        experiment = item["experiment_id"]
        lines.extend((f"• {experiment}: связок {item['links']}, вариантов {item['variants']}.",
                      f"/adfunding experiment {experiment} all 24 0",
                      f"/adfunding experiment {experiment} all 168 0"))
    if not inventory:
        lines.append("На этой странице нет подтверждённых регистраций.")
    if skipped:
        lines.append(f"Пропущенных меток/регистраций: {skipped}; не подтверждены как эксперименты Studio.")
    if next_before is not None:
        lines.append(f"Далее: /adfunding experiments {next_before}")
    if before:
        lines.append("К началу: /adfunding experiments")
    lines.append("Только локальные записи, не подтверждение показа или затрат. Без запуска, изменения бюджета и отправки конверсий.")
    return "\n".join(lines), next_before


def build_studio_experiment_report(*, staff_id: int, parameters: tuple[str,str,int,int],
                                   action_view: bool = False, card_id: str | None = None) -> str:
    """Exact local experiment read through the existing report and cohort owners."""
    import sqlite3
    from datetime import datetime
    from services.admin_ad_links import read_studio_experiment_inventory
    from services.funnel_analytics import direct_entry_breakdown
    from services.growth_autopilot import _verified_acquisition_snapshot, normalize_period, _period_start, _utc_now
    from services.growth_creative_diagnostics import format_studio_experiment_comparison, studio_experiment_entries

    experiment_id,period,horizon,page=parameters
    if period!=normalize_period(period) or horizon not in (24,168) or type(page) is not int or not 0<=page<2000:
        raise ValueError("Некорректный диапазон эксперимента.")
    owner=authorize_studio_experiment(staff_id)
    try:
        scope,inventory=read_studio_experiment_inventory(experiment_id)
        now=_utc_now()
        start=_period_start(period, now=now)
        chooser=_verified_acquisition_snapshot(period,start_utc=datetime.fromisoformat(start) if start else None,
                    end_utc=now,horizon_hours=horizon,studio_scope=scope,as_of_utc=now)
        direct=direct_entry_breakdown(start,now.isoformat(),now=now,studio_scope=scope)
        if read_studio_experiment_inventory(experiment_id)!=(scope,inventory):
            raise ValueError("Регистрации изменились. Откройте свежий отчёт.")
    except PermissionError:
        raise
    except (sqlite3.Error,OSError):
        return "Данные недоступны, никаких изменений."
    if authorize_studio_experiment(staff_id)!=owner:
        raise PermissionError("Права изменились во время проверки.")
    maturity = direct.get("maturity" if horizon == 24 else "maturity_168h", {"complete": False})
    if not action_view:
        text = format_studio_experiment_comparison(inventory, chooser, maturity, experiment_id=experiment_id,
                                                   period=period, horizon_hours=horizon, page=page)
        return text + f"\nРучная проверка автопилота: /adfunding experiment-actions {experiment_id} {period} {horizon} 0\nВсе зарегистрированные эксперименты: /adfunding experiments"
    from services.growth_autopilot_core import (build_growth_action_cards, find_growth_action_card,
        format_growth_action_card, format_growth_action_inbox, studio_experiment_recommendations)
    from services.growth_autopilot_policy import read_policy, recommendations_allowed
    policy = read_policy()
    disabled = ("Текущий режим: "+policy["mode"]+". /adfunding autopilot-mode. GUARDED_AUTO недоступен. "
                "Запуск, изменение бюджета, отправка данных и запись решения заблокированы.")
    if not recommendations_allowed(policy):
        return "Рекомендации выключены; используйте локальный отчёт.\n"+disabled
    entries = studio_experiment_entries(inventory, chooser, maturity, experiment_id=experiment_id, horizon_hours=horizon)
    if entries is None:
        return "Доказательства неполны. Рекомендации и оптимизация заблокированы.\n" + disabled
    cards = build_growth_action_cards(studio_experiment_recommendations(entries, experiment_id=experiment_id,
                                                                       period=period, horizon_hours=horizon, owner_id=staff_id))
    try:
        latest_inventory = read_studio_experiment_inventory(experiment_id)
    except (sqlite3.Error, OSError):
        return "Доказательства недоступны. Рекомендации и оптимизация заблокированы.\n" + disabled
    if latest_inventory != (scope, inventory) or authorize_studio_experiment(staff_id) != owner:
        raise PermissionError("Права или регистрации изменились во время проверки.")
    if read_policy() != policy:
        return "Режим рекомендаций изменился; откройте свежий отчёт. Ни одно действие не выполнено."
    if card_id is not None:
        import re
        if not re.fullmatch(r"ga:h[a-f0-9]{16}", card_id):
            raise ValueError("Недопустимый ID карточки.")
        card = find_growth_action_card(cards, card_id)
        if card is None:
            return "Карточка устарела или относится к другому эксперименту, окну или владельцу. Откройте свежий список.\n" + disabled
        return format_growth_action_card(card, period=period) + "\n" + disabled
    size = 5
    current = cards[page*size:(page+1)*size]
    if not current and page:
        raise ValueError("Страница изменилась. Откройте свежий список.")
    text = format_growth_action_inbox(current, period=period)
    commands = [f"/adfunding experiment-action {experiment_id} {period} {horizon} {card['view_id']}" for card in current]
    if page:
        commands.append(f"/adfunding experiment-actions {experiment_id} {period} {horizon} {page-1}")
    if (page+1)*size < len(cards):
        commands.append(f"/adfunding experiment-actions {experiment_id} {period} {horizon} {page+1}")
    return "\n".join((text, *commands, disabled))
