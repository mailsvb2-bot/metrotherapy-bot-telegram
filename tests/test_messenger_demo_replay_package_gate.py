from __future__ import annotations

from services.db import db
from services.demo_analytics import record_demo_sent
from services.messenger import text_ui, text_ui_router
from services.messenger.entrypoints import register_user_entry


def _new_user(seed: int, platform: str) -> tuple[int, str]:
    external_user_id = str(seed)
    entry = register_user_entry(
        seed,
        platform=platform,
        external_user_id=external_user_id,
        username=None,
        display_name=None,
        first_name=None,
        start_payload="",
    )
    return int(entry.user_id), external_user_id


def _session_count(user_id: int) -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM mood_sessions WHERE user_id=? AND source='demo'",
            (int(user_id),),
        ).fetchone()
    return int(row["n"])


def test_used_demo_is_not_reissued_and_packages_are_shown_for_vk_and_max(monkeypatch):
    monkeypatch.setattr(
        text_ui,
        "package_payment_text",
        lambda **_kwargs: "💳 Тарифы Метротерапии\nПакет 1\nПакет 2\nПакет 3\nПакет 4",
    )
    monkeypatch.setattr(text_ui_router, "can_repeat_demo_for_user", lambda _uid: False)

    cases = (
        ("vk", -932001, "work", "demo_work"),
        ("vk", -932002, "home", "demo_home"),
        ("max", -932003, "work", "demo_work"),
        ("max", -932004, "home", "demo_home"),
    )
    for platform, seed, kind, command in cases:
        user_id, external_user_id = _new_user(seed, platform)
        record_demo_sent(
            user_id,
            kind,
            message_id=abs(seed),
            sent_at_utc="2026-09-28T20:00:00+00:00",
            voice_duration_sec=60,
        )
        before = _session_count(user_id)

        canonical_user_id, replies = text_ui_router.handle_incoming_text(
            seed,
            platform=platform,
            external_user_id=external_user_id,
            text=command,
        )

        assert canonical_user_id == user_id
        assert len(replies) == 2
        assert "уже послушали это демо-аудио" in replies[0].text
        assert "Для продолжения выберите пакет" in replies[0].text
        assert "💳 Тарифы Метротерапии" in replies[1].text
        assert replies[0].meta.get("vk_keyboard") is None
        assert _session_count(user_id) == before
