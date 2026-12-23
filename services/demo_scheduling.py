"""Shared planning of a one-shot free demo on its selected messenger.

Both the Telegram FSM and native text UI write the same durable jobs; only
the existing engine executes them. No provider send happens at selection time.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from config.settings import settings
from core.candidate_access import CandidateDemoScope, candidate_demo_scope, exclusive_candidate_enabled
from services.delivery_preferences import get_user_timezone
from services.demo_analytics import demo_sent_kinds
from services.demo_policy import can_receive_demo_kind
from services.events import log_event
from services.jobs import latest_demo_job_status, replace_demo_schedule
from services.pending import clear_pending, peek_pending, set_pending

UTC = ZoneInfo("UTC")


def resolve_demo_timezone(user_id: int, *, preferred: str | None = None) -> tuple[str, ZoneInfo]:
    candidates = (preferred if preferred is not None else get_user_timezone(int(user_id)),
                  getattr(settings, "TIMEZONE", "UTC"), "UTC")
    for candidate in candidates:
        try:
            name = str(candidate or "").strip()
            if name:
                return name, ZoneInfo(name)
        except (ValueError, ZoneInfoNotFoundError):
            continue
    return "UTC", UTC


def parse_demo_time(value: str) -> tuple[int, int] | None:
    raw = str(value or "").strip().split(":")
    if len(raw) != 2 or not all(part.isascii() and part.isdigit() and len(part) <= 2 for part in raw):
        return None
    hour, minute = map(int, raw)
    return (hour, minute) if 0 <= hour <= 23 and 0 <= minute <= 59 else None


@dataclass(frozen=True)
class DemoScheduleResult:
    ok: bool
    text: str


def schedule_demo(
    user_id: int, *, kind: str, hour: int, minute: int, platform: str,
    timezone_name: str, timezone: ZoneInfo, now_local: datetime,
    scope: CandidateDemoScope | None = None, enqueue=replace_demo_schedule, record=log_event,
) -> DemoScheduleResult:
    if kind not in {"work", "home"} or platform not in {"telegram", "vk", "max"}:
        raise ValueError("invalid demo scheduling target")
    # DST-safe: a local wall time which does not exist is not silently shifted.
    now_utc = now_local.astimezone(UTC)
    choices: list[datetime] = []
    for day_offset in (0, 1):
        day = now_local.date() + timedelta(days=day_offset)
        for fold in (0, 1):
            candidate = datetime(day.year, day.month, day.day, hour, minute, tzinfo=timezone, fold=fold)
            as_utc = candidate.astimezone(UTC)
            if as_utc <= now_utc or as_utc.astimezone(timezone).replace(tzinfo=None) != candidate.replace(tzinfo=None):
                continue
            choices.append(as_utc)
        if choices:
            break
    if not choices:
        return DemoScheduleResult(False, "Это местное время недоступно. Выберите другое время.")
    send_utc = min(choices)
    send_local = send_utc.astimezone(timezone)
    if scope is not None and not scope.accepts(user_id, send_utc.timestamp()):
        deadline = datetime.fromtimestamp(scope.expires_at - 10, timezone)
        return DemoScheduleResult(False,
            f"Временное тестирование заканчивается в {deadline.strftime('%H:%M')} ({timezone_name}). "
            "Выберите время внутри этого окна; отправка за его пределами не запланирована.")
    remind_utc = send_utc - timedelta(minutes=5) if (send_utc - now_utc).total_seconds() > 5 * 60 else None
    # Legacy Telegram payloads keep their existing storage contract.
    payload = {"kind": kind, **({"platform": platform} if platform != "telegram" else {})}
    if not enqueue(user_id, send_utc.isoformat(), payload,
                   reminder_at_utc=remind_utc.isoformat() if remind_utc else None):
        return DemoScheduleResult(False, "Не удалось подтвердить новую отправку. Прежнее расписание не изменено. Выберите другое время.")
    record(user_id, "demo_scheduled", {"kind": kind, "send_utc": send_utc.isoformat(), "timezone": timezone_name, "platform": platform})
    if remind_utc is not None:
        record(user_id, "demo_reminder_scheduled", {"kind": kind, "remind_utc": remind_utc.isoformat(), "timezone": timezone_name, "platform": platform})
    day_label = "сегодня" if send_local.date() == now_local.date() else "завтра"
    text = (f"✅ Отлично. {day_label.capitalize()} в {send_local.strftime('%H:%M')} ({timezone_name}) пришлю шкалу состояния. "
            "После Вашей оценки сразу отправлю демо-транс.\n")
    if remind_utc is not None:
        text += "И мягко напомню за 5 минут до отправки.\n"
    return DemoScheduleResult(True, text)

def describe_demo_schedule(user_id: int, *, now_utc: datetime | None = None) -> tuple[str, str | None]:
    """Return user-safe status plus the route that may be explicitly resumed."""
    now = now_utc or datetime.now(UTC)
    try:
        job = latest_demo_job_status(user_id, now_utc=now.isoformat())
    except (sqlite3.Error, RuntimeError):
        logging.getLogger(__name__).exception("Demo schedule read failed")
        return "Не удалось проверить расписание. Попробуйте открыть меню позже.", None
    if job is None:
        return "", None
    timezone_name, timezone = resolve_demo_timezone(user_id)
    scheduled = datetime.fromisoformat(job.scheduled_at_utc).astimezone(timezone) if job.scheduled_at_utc else None
    attempt = datetime.fromisoformat(job.next_attempt_at_utc).astimezone(timezone)
    channel = {"telegram": "Telegram", "vk": "ВКонтакте", "max": "MAX"}[job.platform]
    route = "Утро" if job.kind == "work" else "Вечер"
    date_label = scheduled.strftime("%d.%m %H:%M") if scheduled else "исходное время не сохранено"
    header = f"🕰 {route}: {date_label} ({timezone_name}), {channel}."
    if job.state == "planned":
        text = "Шкала состояния запланирована."
    elif job.state == "retry":
        text = f"Отправка пока не подтверждена. Следующая попытка с {attempt.strftime('%d.%m %H:%M')}."
    elif job.state in {"due", "processing"}:
        text = "Доставка ещё не подтверждена. Запрос ожидает обработки."
    elif job.state == "failed":
        text = "Не удалось выполнить запланированную отправку."
    else:
        text = "Запрос обработан. Если шкала не видна, начните практику повторно."
    try:
        can_resume = can_receive_demo_kind(user_id, job.kind, demo_sent_kinds(user_id))
    except (sqlite3.Error, RuntimeError):
        logging.getLogger(__name__).exception("Demo access read failed")
        return f"{header}\n{text}\nНе удалось подтвердить возможность повторной отправки.", None
    if not can_resume:
        return f"{header}\nАудио этой бесплатной практики уже отправлялось. Повторная выдача не требуется.", None
    return f"{header}\n{text}", job.kind


def discard_native_demo_schedule_input(user_id: int, platform: str) -> None:
    pending = peek_pending(user_id)
    if pending and pending.kind == "demo_schedule_time" and (pending.data or {}).get("platform") == platform:
        clear_pending(user_id, "demo_schedule_time")


def handle_native_demo_schedule_input(user_id: int, *, platform: str, action: str,
                                      value: str | None, text: str) -> str | None:
    """Consume only this channel's explicit scheduling interaction."""
    if platform not in {"vk", "max"}:
        return None
    pending = peek_pending(user_id)
    scope = candidate_demo_scope() if exclusive_candidate_enabled() else None

    def authorization_available() -> bool:
        if not exclusive_candidate_enabled():
            return True
        from services.scheduler import candidate_demo_scheduler_ready
        return scope is not None and user_id == scope.actor_id and candidate_demo_scheduler_ready()

    if action == "demo_schedule":
        if not authorization_available():
            return "В этом временном тестовом режиме отправка по расписанию отключена."
        timezone_name, _ = resolve_demo_timezone(user_id)
        set_pending(user_id, "demo_schedule_time", {"kind": value, "platform": platform})
        return ("🕰 Укажите местное время начала демо (HH:MM, например 08:30). "
                f"Часовой пояс: {timezone_name}. Для отмены — Меню.")
    if not (pending and pending.kind == "demo_schedule_time" and (pending.data or {}).get("platform") == platform):
        return None
    raw_lower = str(text or "").strip().casefold()
    if action == "start" or raw_lower in {"menu", "/menu", "меню", "отмена", "cancel", "⬅️ меню", "⬅️ назад", "menu:main"}:
        discard_native_demo_schedule_input(user_id, platform)
        return None
    if action != "menu":
        return None
    if not authorization_available():
        discard_native_demo_schedule_input(user_id, platform)
        return "Временное тестирование завершено. Демо не запланировано."
    parsed = parse_demo_time(text)
    if parsed is None:
        return "Укажите время в формате HH:MM (например, 08:30)."
    timezone_name, timezone = resolve_demo_timezone(user_id)
    result = schedule_demo(user_id, kind=str((pending.data or {}).get("kind")),
        hour=parsed[0], minute=parsed[1], platform=platform, timezone_name=timezone_name,
        timezone=timezone, now_local=datetime.now(timezone), scope=scope)
    if result.ok:
        discard_native_demo_schedule_input(user_id, platform)
    return result.text
