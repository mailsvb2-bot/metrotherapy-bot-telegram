from __future__ import annotations

from unittest.mock import AsyncMock

from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

import pytest

from handlers import menu


class FakeUser:
    def __init__(self, user_id: int = 7) -> None:
        self.id = user_id


class FakeMessage:
    def __init__(
        self,
        user_id: int | None = 7,
        *,
        text: str | None = "text",
        caption: str | None = None,
        edit_exc: BaseException | None = None,
    ) -> None:
        self.from_user = FakeUser(user_id) if user_id is not None else None
        self.text = text
        self.caption = caption
        self.edit_exc = edit_exc
        self.answers: list[tuple[str, dict[str, Any]]] = []
        self.edits: list[tuple[str, dict[str, Any]]] = []

    async def answer(self, text: str, **kwargs: Any) -> None:
        self.answers.append((text, kwargs))

    async def edit_text(self, text: str, **kwargs: Any) -> None:
        self.edits.append((text, kwargs))
        if self.edit_exc is not None:
            raise self.edit_exc


class FakeCallback:
    def __init__(
        self,
        user_id: int = 7,
        *,
        message: Any | None = None,
        data: str = "menu_main",
        answer_exc: BaseException | None = None,
    ) -> None:
        self.from_user = FakeUser(user_id)
        self.message = message
        self.data = data
        self.answer_exc = answer_exc
        self.answer_calls = 0

    async def answer(self, *_args: Any, **_kwargs: Any) -> None:
        self.answer_calls += 1
        if self.answer_exc is not None:
            raise self.answer_exc


class FakeState:
    def __init__(self, exc: BaseException | None = None) -> None:
        self.exc = exc
        self.clear_calls = 0

    async def clear(self) -> None:
        self.clear_calls += 1
        if self.exc is not None:
            raise self.exc


async def direct_to_thread(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    return func(*args, **kwargs)


def install_types(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(menu, "Message", FakeMessage)
    monkeypatch.setattr(menu, "CallbackQuery", FakeCallback)


def test_callback_and_user_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    message = FakeMessage(7)
    callback = FakeCallback(8, message=message)
    assert menu._callback_message(callback) is message
    assert menu._callback_message(FakeCallback(message=object())) is None
    assert menu._callback_user_id(callback) == 8
    assert menu._message_user_id(message) == 7
    assert menu._message_user_id(FakeMessage(None)) is None


def test_log_funnel_safe_success_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(menu, "log_event", lambda *args: calls.append(args))
    menu._log_funnel_safe(7, "event", {"x": 1})
    assert calls == [(7, "event", {"x": 1})]

    monkeypatch.setattr(
        menu,
        "log_event",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("analytics")),
    )
    menu._log_funnel_safe(7, "event")


def test_timezone_and_time_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import delivery_preferences as delivery
    monkeypatch.setattr(delivery, "settings", SimpleNamespace(TIMEZONE="UTC"))
    assert delivery._resolved_timezone(None) == "UTC"
    assert delivery._normalize_hhmm("") is None
    assert delivery._normalize_hhmm("8") is None
    assert delivery._normalize_hhmm("aa:10") is None
    assert delivery._normalize_hhmm("24:00") is None
    assert delivery._normalize_hhmm("23:60") is None
    assert delivery._normalize_hhmm("08:05") == "08:05"

@contextmanager
def fake_db(row: Any) -> Iterator[Any]:
    class Conn:
        def execute(self, _sql: str, _params: tuple[Any, ...]) -> Any:
            return SimpleNamespace(fetchone=lambda: row)

    yield Conn()


def test_saved_work_time_used_by_shared_reminder(monkeypatch: pytest.MonkeyPatch) -> None:
    from services import delivery_preferences as delivery, jobs
    row = {"work_time": "09:15"}
    monkeypatch.setattr(delivery, "db", lambda: fake_db(row))
    monkeypatch.setattr(delivery, "get_user_timezone", lambda _uid: "UTC")
    enqueued = []
    monkeypatch.setattr(jobs, "replace_continue_reminder", lambda *args: enqueued.append(args) or True)
    assert "09:15" in delivery.schedule_continue_tomorrow(7)
    assert enqueued[0][2]["hhmm"] == "09:15"


@pytest.mark.asyncio
async def test_safe_edit_success_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    class BadRequest(Exception):
        pass

    monkeypatch.setattr(menu, "TelegramBadRequest", BadRequest)

    media = FakeMessage(text=None, caption=None)
    await menu.safe_edit(media, "new", reply_markup="kb", parse_mode="HTML")
    assert media.answers == [("new", {"reply_markup": "kb", "parse_mode": "HTML"})]

    caption = FakeMessage(text=None, caption="caption")
    await menu.safe_edit(caption, "edited")
    assert caption.edits[0][0] == "edited"

    unchanged = FakeMessage(edit_exc=BadRequest("message is not modified"))
    await menu.safe_edit(unchanged, "same")
    assert unchanged.answers == []

    no_text = FakeMessage(edit_exc=BadRequest("there is no text in the message to edit"))
    await menu.safe_edit(no_text, "replacement", reply_markup="kb")
    assert no_text.answers[-1] == ("replacement", {"reply_markup": "kb", "parse_mode": None})

    broken = FakeMessage(edit_exc=BadRequest("other telegram failure"))
    with pytest.raises(BadRequest, match="other telegram failure"):
        await menu.safe_edit(broken, "replacement")


@pytest.mark.asyncio
async def test_send_main_menu_message_and_missing_user(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(menu, "get_preface", lambda uid, surface: f"preface:{uid}:{surface}\n")
    monkeypatch.setattr(menu, "kb_main_async", AsyncMock(side_effect=lambda user_id: ("main", user_id)))
    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(menu, "_log_funnel_safe", lambda *args: events.append(args))

    missing = FakeMessage(None)
    await menu.send_main_menu(missing)
    assert missing.answers == []

    message = FakeMessage(7)
    await menu.send_main_menu(message)
    assert "preface:7:menu" in message.answers[0][0]
    assert message.answers[0][1]["reply_markup"] == ("main", 7)
    assert events[-1][1] == "funnel_main_menu_opened"


@pytest.mark.asyncio
async def test_send_main_menu_callback_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(menu, "get_preface", lambda *_args: "")
    monkeypatch.setattr(menu, "kb_main_async", AsyncMock(side_effect=lambda user_id: ("main", user_id)))
    monkeypatch.setattr(menu, "_log_funnel_safe", lambda *_args: None)
    edits: list[tuple[Any, ...]] = []

    async def edit(message: Any, text: str, **kwargs: Any) -> None:
        edits.append((message, text, kwargs))

    monkeypatch.setattr(menu, "safe_edit", edit)

    callback = FakeCallback(7, message=FakeMessage(7))
    await menu.send_main_menu(callback)
    assert callback.answer_calls == 1
    assert edits[-1][2]["reply_markup"] == ("main", 7)

    without_message = FakeCallback(7, message=object())
    await menu.send_main_menu(without_message)
    assert without_message.answer_calls == 1

    class ApiError(Exception):
        pass

    monkeypatch.setattr(menu, "TelegramAPIError", ApiError)
    monkeypatch.setattr(menu, "TelegramBadRequest", ApiError)
    failed_answer = FakeCallback(7, message=FakeMessage(7), answer_exc=ApiError("callback"))
    await menu.send_main_menu(failed_answer)
    assert edits[-1][0] is failed_answer.message


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_name", ["cb_menu_main", "cb_menu_main_v2", "cb_back_main"])
async def test_menu_callbacks_clear_state_and_reopen(
    monkeypatch: pytest.MonkeyPatch,
    handler_name: str,
) -> None:
    callback = FakeCallback()
    answered: list[Any] = []
    reopened: list[Any] = []

    async def safe_answer(value: Any) -> None:
        answered.append(value)

    async def reopen(value: Any) -> None:
        reopened.append(value)

    monkeypatch.setattr(menu, "safe_answer_callback", safe_answer)
    monkeypatch.setattr(menu, "send_main_menu", reopen)
    handler = getattr(menu, handler_name)

    state = FakeState()
    await handler(callback, state)
    assert state.clear_calls == 1
    assert answered == [callback]
    assert reopened == [callback]

    failed = FakeState(RuntimeError("state"))
    await handler(callback, failed)
    await handler(callback, None)
    assert failed.clear_calls == 1


@pytest.mark.asyncio
async def test_demo_menu_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    answered: list[Any] = []

    async def safe_answer(value: Any) -> None:
        answered.append(value)

    monkeypatch.setattr(menu, "safe_answer_callback", safe_answer)
    missing = FakeCallback(message=object(), data="demo")
    await menu.cb_demo_menu(missing)
    assert answered == [missing]

    stages: list[tuple[Any, ...]] = []
    events: list[tuple[Any, ...]] = []
    edits: list[tuple[Any, ...]] = []
    monkeypatch.setattr(menu, "set_funnel_stage", lambda *args: stages.append(args))
    monkeypatch.setattr(menu, "get_preface", lambda uid, surface: f"p:{uid}:{surface}\n")
    monkeypatch.setattr(menu, "_log_funnel_safe", lambda *args: events.append(args))
    monkeypatch.setattr(menu, "kb_demo_kind", lambda: "demo-kb")

    async def edit(message: Any, text: str, **kwargs: Any) -> None:
        edits.append((message, text, kwargs))

    monkeypatch.setattr(menu, "safe_edit", edit)
    callback = FakeCallback(7, message=FakeMessage(7), data="demo")
    await menu.cb_demo_menu(callback)
    assert stages == [(7, "d0")]
    assert events[-1][1] == "funnel_demo_clicked"
    assert "Бесплатная практика" in edits[-1][1]
    assert edits[-1][2]["reply_markup"] == "demo-kb"


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz: ZoneInfo | None = None) -> FixedDateTime:
        base = cls(2026, 7, 21, 9, 0, 0, tzinfo=ZoneInfo("UTC"))
        return base.astimezone(tz) if tz is not None else base


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("row", "morning", "expected_hhmm"),
    [
        ({"work_time": "09:15"}, "08:30", "09:15"),
        ({"work_time": "bad"}, "07:40", "07:40"),
        (None, "invalid", "08:30"),
    ],
)
async def test_continue_tomorrow_schedules_deterministically(
    monkeypatch: pytest.MonkeyPatch,
    row: Any,
    morning: str,
    expected_hhmm: str,
) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    from services import delivery_preferences as delivery, jobs
    monkeypatch.setattr(delivery, "utc_now", lambda: FixedDateTime.now(ZoneInfo("UTC")))
    monkeypatch.setattr(delivery, "get_user_timezone", lambda _uid: "UTC")
    monkeypatch.setattr(delivery, "settings", SimpleNamespace(MORNING_TIME=morning, TIMEZONE="UTC"))
    monkeypatch.setattr(delivery, "db", lambda: fake_db(row))
    monkeypatch.setattr(menu, "kb_back_main", lambda: "back-kb")
    enqueued: list[tuple[Any, ...]] = []
    monkeypatch.setattr(jobs, "replace_continue_reminder", lambda *args: enqueued.append(args) or True)

    async def safe_answer(_cb: Any) -> None:
        return None

    monkeypatch.setattr(menu, "safe_answer_callback", safe_answer)
    callback = FakeCallback(7, message=FakeMessage(7), data="remind:continue_tomorrow")
    await menu.cb_remind_continue_tomorrow(callback)

    assert len(enqueued) == 1
    args = enqueued[0]
    assert args[0] == 7
    assert args[2]["hhmm"] == expected_hhmm
    assert args[1].startswith(f"2026-07-22T{expected_hhmm}")
    assert expected_hhmm in callback.message.answers[-1][0]
    assert callback.message.answers[-1][1]["reply_markup"] == "back-kb"


@pytest.mark.asyncio
async def test_continue_tomorrow_without_message_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)

    async def safe_answer(_cb: Any) -> None:
        return None

    monkeypatch.setattr(menu, "safe_answer_callback", safe_answer)
    callback = FakeCallback(message=object(), data="remind:continue_tomorrow")
    await menu.cb_remind_continue_tomorrow(callback)


@pytest.mark.asyncio
async def test_main_menu_replies_before_noncritical_funnel_log(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(menu, "get_preface", lambda *_args: "")
    monkeypatch.setattr(menu, "kb_main_async", AsyncMock(side_effect=lambda user_id: ("main", user_id)))
    message = FakeMessage(7)
    seen: list[int] = []

    def log_after_reply(*_args: Any) -> None:
        seen.append(len(message.answers))

    monkeypatch.setattr(menu, "_log_funnel_safe", log_after_reply)
    await menu.send_main_menu(message)

    assert len(message.answers) == 1
    assert seen == [1]


@pytest.mark.asyncio
async def test_main_menu_attributes_slow_telegram_stage_without_user_data(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(menu, "get_preface", lambda *_args: "")
    monkeypatch.setattr(menu, "kb_main_async", AsyncMock(side_effect=lambda user_id: ("main", user_id)))
    monkeypatch.setattr(menu, "_log_funnel_safe", lambda *_args: None)

    # The clock sequence models quick preface, slow outbound delivery, quick analytics.
    readings = iter([0.0, 0.1, 0.2, 0.25, 0.3, 2.3, 2.4, 2.5])
    monkeypatch.setattr(menu, "time", SimpleNamespace(monotonic=lambda: next(readings)))
    warnings: list[tuple[str, int]] = []

    class _Recorder:
        def warning(self, template: str, value: int) -> None:
            warnings.append((template, value))

    monkeypatch.setattr(menu, "logging", SimpleNamespace(getLogger=lambda *_args: _Recorder()))
    await menu.send_main_menu(FakeMessage(7))

    assert len(warnings) == 1
    assert "stage=telegram_delivery" in warnings[0][0]
    assert warnings[0][1] == 2100
    assert "user_id" not in warnings[0][0]


@pytest.mark.asyncio
async def test_main_menu_builds_staff_keyboard_off_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    install_types(monkeypatch)
    calls: list[str] = []

    async def trace_thread(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        calls.append(fn.__name__)
        return fn(*args, **kwargs)

    monkeypatch.setattr(menu.asyncio, "to_thread", trace_thread)
    monkeypatch.setattr(menu, "get_preface", lambda *_args: "")

    def _log_funnel_safe(*_args: Any) -> None:
        return None

    from keyboards import inline

    def kb_main(uid: int):
        return ("kb", uid)

    monkeypatch.setattr(menu, "_log_funnel_safe", _log_funnel_safe)
    monkeypatch.setattr(inline, "kb_main", kb_main)

    message = FakeMessage(7)
    await menu.send_main_menu(message)
    assert message.answers[0][1]["reply_markup"] == ("kb", 7)
    assert "kb_main" in calls
    assert calls.index("kb_main") < calls.index("_log_funnel_safe")


@pytest.mark.asyncio
async def test_demo_menu_shows_selected_messenger_and_resume_only_for_its_account(monkeypatch):
    from datetime import timedelta
    from core.time_utils import utc_now
    from services.jobs import replace_demo_schedule

    install_types(monkeypatch)
    uid = 812357
    scheduled = utc_now().replace(microsecond=0) + timedelta(minutes=10)
    assert replace_demo_schedule(uid, scheduled.isoformat(), {"kind": "home", "platform": "max"})
    monkeypatch.setattr(menu, "_log_funnel_safe", lambda *_args: None)
    monkeypatch.setattr(menu, "set_funnel_stage", lambda *_args: None)
    monkeypatch.setattr(menu, "get_preface", lambda *_args: "")
    edits = []

    async def edit(message, text, **kwargs):
        edits.append((text, kwargs["reply_markup"]))

    monkeypatch.setattr(menu, "safe_edit", edit)
    await menu.cb_demo_menu(FakeCallback(uid, message=FakeMessage(uid), data="demo"))
    text, keyboard = edits[-1]
    assert "MAX" in text and "Шкала состояния запланирована" in text
    assert any(btn.callback_data == "demo:other:home" for row in keyboard.inline_keyboard for btn in row)
    await menu.cb_demo_menu(FakeCallback(uid+1, message=FakeMessage(uid+1), data="demo"))
    text, keyboard = edits[-1]
    assert "MAX" not in text
    assert all(not str(btn.callback_data).startswith("demo:other:") for row in keyboard.inline_keyboard for btn in row)


@pytest.mark.asyncio
async def test_telegram_reminder_callback_uses_actual_saved_timezone_and_queue(monkeypatch):
    from datetime import timezone
    from core.time_utils import normalize_utc_iso
    from services import delivery_preferences as delivery
    from services.db import db

    install_types(monkeypatch)
    monkeypatch.setattr(menu.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(menu, "safe_answer_callback", AsyncMock())
    monkeypatch.setattr(delivery, "utc_now", lambda: datetime(2027, 3, 27, 12, tzinfo=timezone.utc))
    monkeypatch.setattr(delivery.settings, "TIMEZONE", "UTC")
    uid = 885168
    delivery.set_user_timezone(uid, "Europe/Amsterdam")
    with db() as conn:
        conn.execute("INSERT INTO users(user_id,joined_at,work_time) VALUES(?,?,?) ON CONFLICT(user_id) DO NOTHING",
                     (uid, "2026-01-01T00:00:00+00:00", "02:30"))
    cb = FakeCallback(uid, message=FakeMessage(uid), data="remind:continue_tomorrow")
    await menu.cb_remind_continue_tomorrow(cb)
    assert "03:30" in cb.message.answers[-1][0] and "Europe/Amsterdam" in cb.message.answers[-1][0]
    with db() as conn:
        rows = conn.execute("SELECT run_at_utc FROM jobs WHERE user_id=? AND job_type='remind_continue' AND done_at IS NULL", (uid,)).fetchall()
        assert len(rows) == 1 and normalize_utc_iso(rows[0][0]) == "2027-03-28T01:30:00+00:00"
