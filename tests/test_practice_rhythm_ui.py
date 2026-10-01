from __future__ import annotations

from types import SimpleNamespace

import pytest

from handlers.audio import _route_keyboard
from services.messenger import text_ui as ui


def _install_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui, "normalize_platform", lambda value: str(value).lower())
    monkeypatch.setattr(ui, "parse_score_text", lambda _text: None)
    monkeypatch.setattr(
        ui,
        "register_user_entry",
        lambda *_args, **_kwargs: SimpleNamespace(user_id=91, linked_via_bridge=False),
    )
    monkeypatch.setattr(ui, "peek_pending", lambda _uid: None)
    monkeypatch.setattr(ui, "pop_pending", lambda _uid: None)


def _reply(monkeypatch: pytest.MonkeyPatch, text: str) -> ui.MessengerReply:
    _install_entry(monkeypatch)
    _uid, replies = ui.handle_incoming_text(
        5,
        platform="vk",
        external_user_id="external",
        text=text,
        username="user",
        display_name="Name",
        first_name="First",
    )
    return replies[0]


def test_telegram_full_route_exposes_rhythm_control() -> None:
    callbacks = [
        str(button.callback_data or "")
        for row in _route_keyboard().inline_keyboard
        for button in row
    ]
    assert "practice:rhythm" in callbacks


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("daily", "single_daily"),
        ("1 в день", "single_daily"),
        ("morning", "morning_only"),
        ("только утро", "morning_only"),
        ("evening", "evening_only"),
        ("только вечер", "evening_only"),
        ("both", "both"),
        ("утро+вечер", "both"),
        ("pause", "paused"),
        ("пауза", "paused"),
    ],
)
def test_rhythm_mode_aliases(raw: str, expected: str) -> None:
    assert ui._normalize_rhythm_mode(raw) == expected


def test_cross_messenger_rhythm_command_persists_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, str]] = []
    monkeypatch.setattr(ui, "set_delivery_mode", lambda uid, mode: calls.append((uid, mode)) or mode)
    monkeypatch.setattr(ui, "render_rhythm_text", lambda uid: f"🕒 Ритм практик для {uid}")

    reply = _reply(monkeypatch, "rhythm both")

    assert calls == [(91, "both")]
    assert reply.text.startswith("✅ Ритм обновлён.")
    assert "Ритм практик для 91" in reply.text
    assert reply.meta["vk_keyboard"] == "practice_rhythm"


def test_cross_messenger_rhythm_rejects_unknown_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, str]] = []
    monkeypatch.setattr(ui, "set_delivery_mode", lambda uid, mode: calls.append((uid, mode)) or mode)

    reply = _reply(monkeypatch, "rhythm teleport")

    assert calls == []
    assert "Не смог распознать ритм" in reply.text
    assert reply.meta["vk_keyboard"] == "practice_rhythm"
