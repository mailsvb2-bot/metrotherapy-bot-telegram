from __future__ import annotations

from services.db import db
from services.messenger.text_ui import handle_incoming_text
from services.messenger.entrypoints import register_user_entry
from services.mood import create_session
from services.mood_text_flow import find_pending_pre_session_id, find_pending_post_session_id


def _new_user(seed: int, *, platform: str = "vk") -> tuple[int, str]:
    entry = register_user_entry(
        seed,
        platform=platform,
        external_user_id=str(seed),
        username=None,
        display_name=None,
        first_name=None,
        start_payload="",
    )
    return int(entry.user_id), str(seed)


def test_admin_panel_is_not_exposed_in_vk_or_max_menu_text():
    for platform, user_id in [("vk", -930001), ("max", -930002)]:
        canonical_user_id, replies = handle_incoming_text(
            user_id,
            platform=platform,
            external_user_id=str(user_id),
            text="start",
        )
        joined = "\n".join(reply.text for reply in replies)
        assert canonical_user_id
        assert "🛠 Панель" not in joined
        assert "Попробовать бесплатно" in joined
        assert "Полный маршрут" in joined
        assert "Погода" in joined


def test_vk_pending_pre_score_treats_plus_one_as_score_not_demo_alias():
    user_id, external_user_id = _new_user(-930101, platform="vk")
    session_id = create_session(
        user_id,
        kind="work",
        source="settings",
        day="2026-06-01",
        slot="morning",
        scheduled_at=None,
        anchor_id=1,
    )
    assert int(session_id)
    assert find_pending_pre_session_id(user_id) is not None

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="vk",
        external_user_id=external_user_id,
        text="+1",
    )

    assert canonical_user_id == user_id
    assert replies
    assert replies[0].kind == "auto_pre_score"
    assert replies[0].meta.get("score") == "1"


def test_max_score_payload_value_reaches_pre_score_transition():
    user_id, external_user_id = _new_user(-930201, platform="max")
    session_id = create_session(
        user_id,
        kind="home",
        source="settings",
        day="2026-06-01",
        slot="evening",
        scheduled_at=None,
        anchor_id=2,
    )
    assert int(session_id)
    assert find_pending_pre_session_id(user_id) is not None

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="max",
        external_user_id=external_user_id,
        text="+1",
    )

    assert canonical_user_id == user_id
    assert replies
    assert replies[0].kind == "auto_pre_score"
    assert replies[0].meta.get("score") == "1"


def test_weather_city_pending_allows_back_navigation_without_saving_city():
    user_id, external_user_id = _new_user(-930401, platform="max")

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="max",
        external_user_id=external_user_id,
        text="weather_city",
    )
    assert canonical_user_id == user_id
    assert replies[0].meta.get("vk_keyboard") == "weather_city"

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="max",
        external_user_id=external_user_id,
        text="⬅️ Меню",
    )

    assert canonical_user_id == user_id
    joined = "\n".join(reply.text for reply in replies)
    assert "Главное меню" in joined



def _age_session_out(session_id: int) -> None:
    with db() as conn:
        conn.execute(
            """
            UPDATE mood_sessions
            SET created_at_utc=?, updated_at_utc=?
            WHERE id=?
            """.strip(),
            ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", int(session_id)),
        )


def test_stale_pre_session_does_not_hijack_plain_numeric_menu_input():
    user_id, external_user_id = _new_user(-930501, platform="vk")
    session_id = create_session(
        user_id,
        kind="work",
        source="settings",
        day="2026-01-01",
        slot="morning",
        scheduled_at=None,
        anchor_id=1,
    )
    _age_session_out(int(session_id))

    assert find_pending_pre_session_id(user_id) is None

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="vk",
        external_user_id=external_user_id,
        text="3",
    )

    assert canonical_user_id == user_id
    assert replies
    assert replies[0].kind == "text"
    assert "Главное меню" in replies[0].text


def test_stale_post_session_does_not_hijack_plain_numeric_menu_input():
    user_id, external_user_id = _new_user(-930502, platform="max")
    session_id = create_session(
        user_id,
        kind="home",
        source="settings",
        day="2026-01-01",
        slot="evening",
        scheduled_at=None,
        anchor_id=2,
    )
    with db() as conn:
        conn.execute(
            """
            UPDATE mood_sessions
            SET pre_score=?, audio_sent=1, created_at_utc=?, updated_at_utc=?
            WHERE id=?
            """.strip(),
            (2, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", int(session_id)),
        )

    assert find_pending_post_session_id(user_id) is None

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="max",
        external_user_id=external_user_id,
        text="3",
    )

    assert canonical_user_id == user_id
    assert replies
    assert replies[0].kind == "text"
    assert "Главное меню" in replies[0].text


def test_fresh_post_session_still_routes_plain_numeric_score():
    user_id, external_user_id = _new_user(-930503, platform="max")
    session_id = create_session(
        user_id,
        kind="home",
        source="settings",
        day="2026-09-26",
        slot="evening",
        scheduled_at=None,
        anchor_id=2,
    )
    with db() as conn:
        conn.execute(
            "UPDATE mood_sessions SET pre_score=?, audio_sent=1 WHERE id=?",
            (2, int(session_id)),
        )

    assert find_pending_post_session_id(user_id) == int(session_id)

    canonical_user_id, replies = handle_incoming_text(
        user_id,
        platform="max",
        external_user_id=external_user_id,
        text="3",
    )

    assert canonical_user_id == user_id
    assert replies
    assert replies[0].kind == "auto_post_score"
    assert replies[0].meta.get("score") == "3"


def test_vk_weather_city_back_label_is_navigation_not_city():
    user_id, external_user_id = _new_user(-930402, platform="vk")
    handle_incoming_text(user_id, platform="vk", external_user_id=external_user_id, text="weather_city")
    uid, replies = handle_incoming_text(user_id, platform="vk", external_user_id=external_user_id, text="⬅️ Назад")
    assert uid == user_id
    assert "Главное меню" in "\n".join(reply.text for reply in replies)
