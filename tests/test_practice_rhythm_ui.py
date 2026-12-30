from __future__ import annotations

from types import SimpleNamespace

import pytest

from handlers import audio as telegram_audio
from services.messenger import text_ui as ui
from services.practice_token_contract import parse_delivery_mode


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
        for row in telegram_audio._route_keyboard().inline_keyboard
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
    assert parse_delivery_mode(raw) == expected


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


class _FakeTelegramMessage:
    def __init__(self) -> None:
        self.answers: list[tuple[str, dict[str, object]]] = []
        self.chat = SimpleNamespace(type="private", id=77)

    async def answer(self, text: str, **kwargs: object) -> None:
        self.answers.append((text, kwargs))


async def _noop_answer_callback(_cb: object) -> None:
    return None


@pytest.mark.asyncio
async def test_telegram_rhythm_callback_renders_existing_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _FakeTelegramMessage()
    callback = SimpleNamespace(from_user=SimpleNamespace(id=77,is_bot=False,username=None,first_name="Synthetic"), data="practice:rhythm")
    monkeypatch.setattr(telegram_audio, "safe_answer_callback", _noop_answer_callback)
    monkeypatch.setattr(telegram_audio, "_callback_message", lambda _cb: message)
    monkeypatch.setattr(telegram_audio, "render_rhythm_text", lambda uid: f"rhythm:{uid}")
    monkeypatch.setattr(telegram_audio, "kb_practice_rhythm", lambda: "keyboard")

    await telegram_audio.practice_rhythm(callback)

    assert message.answers == [("rhythm:77", {"reply_markup": "keyboard"})]


@pytest.mark.asyncio
async def test_telegram_rhythm_callback_without_message_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    callback = SimpleNamespace(from_user=SimpleNamespace(id=77,is_bot=False,username=None,first_name="Synthetic"), data="practice:rhythm")
    monkeypatch.setattr(telegram_audio, "safe_answer_callback", _noop_answer_callback)
    monkeypatch.setattr(telegram_audio, "_callback_message", lambda _cb: None)
    monkeypatch.setattr(
        telegram_audio,
        "render_rhythm_text",
        lambda _uid: (_ for _ in ()).throw(AssertionError("must not render")),
    )

    await telegram_audio.practice_rhythm(callback)


@pytest.mark.asyncio
async def test_telegram_rhythm_set_rejects_unknown_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _FakeTelegramMessage()
    callback = SimpleNamespace(from_user=SimpleNamespace(id=77,is_bot=False,username=None,first_name="Synthetic"), data="practice:rhythm:set:teleport")
    writes: list[tuple[int, str]] = []
    monkeypatch.setattr(telegram_audio, "safe_answer_callback", _noop_answer_callback)
    monkeypatch.setattr(telegram_audio, "_callback_message", lambda _cb: message)
    monkeypatch.setattr(telegram_audio, "set_delivery_mode", lambda uid, mode: writes.append((uid, mode)))
    monkeypatch.setattr(telegram_audio, "kb_practice_rhythm", lambda: "keyboard")

    await telegram_audio.practice_rhythm_set(callback)

    assert writes == []
    assert "Не удалось распознать" in message.answers[0][0]
    assert message.answers[0][1]["reply_markup"] == "keyboard"


@pytest.mark.asyncio
async def test_telegram_rhythm_set_persists_canonical_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    message = _FakeTelegramMessage()
    callback = SimpleNamespace(from_user=SimpleNamespace(id=77,is_bot=False,username=None,first_name="Synthetic"), data="practice:rhythm:set:both")
    writes: list[tuple[int, str]] = []
    monkeypatch.setattr(telegram_audio, "safe_answer_callback", _noop_answer_callback)
    monkeypatch.setattr(telegram_audio, "_callback_message", lambda _cb: message)
    monkeypatch.setattr(telegram_audio, "set_delivery_mode", lambda uid, mode: writes.append((uid, mode)) or mode)
    monkeypatch.setattr(telegram_audio, "render_rhythm_text", lambda uid: f"rhythm:{uid}")
    monkeypatch.setattr(telegram_audio, "kb_practice_rhythm", lambda: "keyboard")

    await telegram_audio.practice_rhythm_set(callback)

    assert writes == [(77, "both")]
    assert message.answers == [
        ("✅ Ритм обновлён.\n\nrhythm:77", {"reply_markup": "keyboard"})
    ]


@pytest.mark.asyncio
async def test_telegram_rhythm_set_without_message_does_not_write(monkeypatch: pytest.MonkeyPatch) -> None:
    callback = SimpleNamespace(from_user=SimpleNamespace(id=77,is_bot=False,username=None,first_name="Synthetic"), data=None)
    writes: list[tuple[int, str]] = []
    monkeypatch.setattr(telegram_audio, "safe_answer_callback", _noop_answer_callback)
    monkeypatch.setattr(telegram_audio, "_callback_message", lambda _cb: None)
    monkeypatch.setattr(telegram_audio, "set_delivery_mode", lambda uid, mode: writes.append((uid, mode)))

    await telegram_audio.practice_rhythm_set(callback)

    assert writes == []
