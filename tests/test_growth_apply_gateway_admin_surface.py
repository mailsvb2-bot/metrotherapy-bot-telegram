from __future__ import annotations

import pytest

from handlers.admin_reports import growth_autopilot


def _callbacks(markup) -> list[str]:
    out: list[str] = []
    for row in markup.inline_keyboard:
        for button in row:
            data = getattr(button, "callback_data", None)
            if data:
                out.append(str(data))
    return out


def test_guarded_apply_admin_surface_is_read_only():
    callbacks = _callbacks(growth_autopilot._apply_kb("today"))

    assert "admin:growth:autopilot:conversions:today" in callbacks
    assert "admin:growth:autopilot:report:today" in callbacks
    assert not any("approve" in callback for callback in callbacks)
    assert not any("reject" in callback for callback in callbacks)
    assert not any("dispatch" in callback for callback in callbacks)
    assert not any("execute" in callback for callback in callbacks)


async def _open_card_view(callback, monkeypatch, state):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from handlers import admin_inline_common
    from services import growth_autopilot as service
    message = SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock())
    monkeypatch.setattr(admin_inline_common, "_callback_message", lambda cb: message)
    monkeypatch.setattr(service, "build_growth_autopilot_snapshot", lambda period: state)
    cb = SimpleNamespace(data=callback, message=message)
    assert await growth_autopilot.run(cb, None, SimpleNamespace(), None)
    return message


@pytest.mark.asyncio
async def test_growth_inbox_buttons_open_named_cohort_and_fail_closed_when_evidence_changes(monkeypatch):
    from services.growth_autopilot_core import recommendation
    def make(title, evidence):
        return recommendation(priority="yellow", kind="verified_entry_drop", title=title,
                              evidence=[evidence], action="Проверить переход", confidence="medium")
    a = make("Первая кампания", "20 переходов")
    b = make("Вторая кампания", "25 переходов")
    state = {"period":"week", "recommendations":[a,b]}
    msg = await _open_card_view("admin:growth:autopilot:inbox:week", monkeypatch, state)
    buttons = [button for row in msg.edit_text.call_args.kwargs["reply_markup"].inline_keyboard
               for button in row if ":action:" in button.callback_data]
    assert len(buttons) == 2 and all(len(button.callback_data.encode()) <= 64 for button in buttons)
    callback = buttons[1].callback_data
    state["recommendations"] = [b,a]
    msg = await _open_card_view(callback, monkeypatch, state)
    assert "Вторая кампания" in msg.edit_text.call_args.args[0]
    assert "25 переходов" in msg.edit_text.call_args.args[0]
    state["recommendations"] = [a, make("Вторая кампания", "26 переходов")]
    msg = await _open_card_view(callback, monkeypatch, state)
    assert "Карточка не найдена" in msg.edit_text.call_args.args[0]


@pytest.mark.asyncio
async def test_growth_long_report_preserves_complete_evidence_and_navigation(monkeypatch):
    from services import growth_autopilot as service
    text = "Отчёт\n" + "📊 доказательство\n" * 550
    monkeypatch.setattr(service,"build_growth_autopilot_report",lambda period: text)
    msg = await _open_card_view("admin:growth:autopilot:report:week", monkeypatch, {})
    from core.telegram_text import telegram_report_pages
    pages = telegram_report_pages(text)
    assert msg.edit_text.call_args.args[0].endswith(pages[0])
    assert [call.args[0] for call in msg.answer.call_args_list] == pages[1:]
    assert msg.edit_text.call_args.kwargs["reply_markup"]
